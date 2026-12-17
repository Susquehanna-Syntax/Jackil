from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.tenancy.models import default_organization_id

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

    def __str__(self):
        return self.name

    @classmethod
    def active(cls):
        """The active schedule, or None (None \u21d2 treat as 24/7)."""
        return cls.objects.filter(is_active=True).order_by("id").first()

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


class SLATarget(models.Model):
    PRIORITY_CHOICES = [
        ("critical", "Critical"),
        ("high", "High"),
        ("medium", "Medium"),
        ("low", "Low"),
    ]
    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    name = models.CharField(max_length=100, blank=True, default="")
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES, unique=True)
    response_minutes = models.PositiveIntegerField(default=240)
    resolution_minutes = models.PositiveIntegerField(default=1440)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["priority"]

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
