from decimal import Decimal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.utils import timezone

from apps.tenancy.managers import TenantManager
from apps.tenancy.models import Organization, default_organization_id

WEEKDAYS = [(0, "Mon"), (1, "Tue"), (2, "Wed"), (3, "Thu"), (4, "Fri"), (5, "Sat"), (6, "Sun")]


def default_timezone():
    """The schedule's IANA zone when none is set: the deployment-wide default."""
    return settings.TIME_ZONE


class BusinessSchedule(models.Model):
    MODE_CHOICES = [("24_7", "24 / 7"), ("business", "Business hours")]
    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    name = models.CharField(max_length=100, default="Default schedule")
    mode = models.CharField(max_length=10, choices=MODE_CHOICES, default="24_7")
    workday_start = models.TimeField(default="09:00")
    workday_end = models.TimeField(default="17:00")
    workdays = models.CharField(
        max_length=20, default="0,1,2,3,4", help_text="Comma weekday ints, Mon=0"
    )
    timezone = models.CharField(
        max_length=64,
        default=default_timezone,
        help_text="IANA zone the workday window belongs to, e.g. America/New_York",
    )
    is_active = models.BooleanField(default=True)

    objects = TenantManager()

    def __str__(self):
        return self.name

    @classmethod
    def active(cls, organization):
        """The organization's active schedule, or None (None \u21d2 treat as 24/7)."""
        return cls.objects.for_org(organization).filter(is_active=True).order_by("id").first()

    def workday_set(self):
        return {int(x) for x in self.workdays.split(",") if x.strip().isdigit()}

    def zone(self):
        """The schedule's zone, falling back to the deployment default. The DB
        column carries no check constraint, so a row seeded by an old migration
        or edited by hand can hold an empty or unknown name."""
        try:
            return ZoneInfo(self.timezone) if self.timezone else ZoneInfo(default_timezone())
        except (ValueError, ZoneInfoNotFoundError):
            return ZoneInfo(default_timezone())


class Holiday(models.Model):
    schedule = models.ForeignKey(
        BusinessSchedule, on_delete=models.CASCADE, related_name="holidays"
    )
    date = models.DateField()
    name = models.CharField(max_length=100)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["schedule", "date"], name="uniq_holiday_schedule_date")
        ]

    def __str__(self):
        return f"{self.date}: {self.name}"


class SLAPolicy(models.Model):
    """A named set of SLA targets for an organization, or one of its departments.

    The most specific active policy wins: the department's, then the
    organization's, then the organization's default."""

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    department = models.ForeignKey(
        "accounts.Department", null=True, blank=True, on_delete=models.PROTECT
    )
    name = models.CharField(max_length=100)
    is_default = models.BooleanField(default=False)
    active = models.BooleanField(default=True)
    #: Null means "whatever schedule of the organization is active right now".
    schedule = models.ForeignKey(BusinessSchedule, null=True, blank=True, on_delete=models.SET_NULL)
    warn_at_percent = models.PositiveIntegerField(
        "warn at (%)",
        default=75,
        validators=[MinValueValidator(1), MaxValueValidator(100)],
        help_text="How much of a target's time, or of the monthly hours, is used by then. "
        "At 100 there is no warning before a target is missed.",
    )
    monthly_hours_allowance = models.DecimalField(
        "hours per month",
        max_digits=6,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(Decimal("0.25"))],
        help_text="Billable time on the tickets of this policy is compared with it. "
        "Empty: no limit.",
    )

    objects = TenantManager()

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["organization"],
                condition=models.Q(is_default=True),
                name="uniq_default_sla_policy_per_organization",
            )
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        # A new default takes over from the old one, or neither changes.
        with transaction.atomic():
            if self.is_default:
                SLAPolicy.objects.filter(
                    is_default=True, organization=self.organization_id
                ).exclude(pk=self.pk).update(is_default=False)
            super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        errors = {}
        if self.schedule_id and self.schedule.organization_id != self.organization_id:
            errors["schedule"] = "Choose a schedule of this organization."
        others = SLAPolicy.objects.exclude(pk=self.pk)
        if self.department_id and self.department.organization_id != self.organization_id:
            errors["department"] = "Choose a department of this organization."
        elif (
            self.active
            and not self.is_default
            and others.filter(
                active=True,
                is_default=False,
                organization=self.organization_id,
                department=self.department_id,
            ).exists()
        ):
            errors["name"] = "Another active policy already covers the same tickets."
        if self.is_default and not self.active:
            errors["active"] = "The default policy must stay active: it covers every other ticket."
        if not self.is_default and SLAPolicy.objects.filter(pk=self.pk, is_default=True).exists():
            errors["is_default"] = "Make another policy the default instead of clearing this one."
        if errors:
            raise ValidationError(errors)

    @classmethod
    def default(cls, organization):
        """The organization's fallback policy, created on first use. A new
        organization starts with the targets of the instance's default one."""
        with transaction.atomic():
            policy, created = cls.objects.get_or_create(
                organization=organization, is_default=True, defaults={"name": "Default"}
            )
            if created and not organization.is_default:
                policy.copy_targets_from(cls.default(Organization.default()))
        return policy

    def copy_targets_from(self, source):
        SLATarget.objects.bulk_create(
            SLATarget(
                policy=self,
                organization_id=self.organization_id,
                name=target.name,
                priority=target.priority,
                response_minutes=target.response_minutes,
                resolution_minutes=target.resolution_minutes,
                active=target.active,
            )
            for target in source.targets.all()
        )


class SLATarget(models.Model):
    PRIORITY_CHOICES = [
        ("critical", "Critical"),
        ("high", "High"),
        ("medium", "Medium"),
        ("low", "Low"),
    ]
    policy = models.ForeignKey(SLAPolicy, on_delete=models.CASCADE, related_name="targets")
    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    name = models.CharField(max_length=100, blank=True, default="")
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES)
    response_minutes = models.PositiveIntegerField(default=240)
    resolution_minutes = models.PositiveIntegerField(default=1440)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["priority"]
        constraints = [
            models.UniqueConstraint(
                fields=["policy", "priority"], name="uniq_sla_target_policy_priority"
            )
        ]

    def __str__(self):
        return f"SLA[{self.priority}] {self.response_minutes}/{self.resolution_minutes}m"


class SlaCheckStatus(models.Model):
    """Singleton row (pk 1) recording the last ``check_sla`` run."""

    last_run_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=255, blank=True, default="")

    def __str__(self):
        if self.last_run_at is None:
            return "SLA check has never run"
        return f"SLA check {timezone.localtime(self.last_run_at):%Y-%m-%d %H:%M:%S}"

    @classmethod
    def get_solo(cls):
        return cls.objects.get_or_create(pk=1)[0]
