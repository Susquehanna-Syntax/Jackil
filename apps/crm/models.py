"""What a consulting business keeps about its clients.

A client company is an ``Organization`` and a contact is a customer in it; these
rows only add to them. Either may have no row yet: ``of()`` then answers with an
unsaved one.
"""

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.utils import timezone

from apps.tenancy.managers import TenantManager, TenantQuerySet


class CompanyProfile(models.Model):
    STATUS_CHOICES = [
        ("lead", "Lead"),
        ("prospect", "Prospect"),
        ("client", "Client"),
        ("former", "Former client"),
    ]

    organization = models.OneToOneField(
        "tenancy.Organization", on_delete=models.CASCADE, related_name="crm"
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="lead")
    industry = models.CharField(max_length=100, blank=True, default="")
    website = models.URLField(blank=True, default="")
    phone = models.CharField(max_length=40, blank=True, default="")
    billing_email = models.EmailField(blank=True, default="")
    address = models.CharField("street address", max_length=300, blank=True, default="")
    city = models.CharField(max_length=100, blank=True, default="")
    region = models.CharField("state or region", max_length=100, blank=True, default="")
    postal_code = models.CharField(max_length=20, blank=True, default="")
    country = models.CharField(max_length=100, blank=True, default="")
    tax_id = models.CharField("tax ID", max_length=50, blank=True, default="")
    account_owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crm_companies",
    )
    payment_terms_days = models.PositiveSmallIntegerField(
        "payment terms (days)", default=30, validators=[MaxValueValidator(365)]
    )
    hourly_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
        help_text="Leave empty to use your usual rates.",
    )
    notes = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    def __str__(self):
        return f"{self.organization} ({self.get_status_display()})"

    @classmethod
    def of(cls, organization):
        """An organization from before the CRM is a client already."""
        return cls.objects.filter(organization=organization).first() or cls(
            organization=organization, status="client"
        )


class ContactQuerySet(TenantQuerySet):
    organization_path = "user__organization"


class ContactProfile(models.Model):
    """More about a customer. Their name, email and phone are on the user."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="crm_contact"
    )
    job_title = models.CharField(max_length=120, blank=True, default="")
    mobile = models.CharField(max_length=40, blank=True, default="")
    primary = models.BooleanField("primary contact", default=False)
    billing_contact = models.BooleanField(default=False)
    marketing_opt_in = models.BooleanField("agreed to marketing email", default=False)
    notes = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = models.Manager.from_queryset(ContactQuerySet)()

    def __str__(self):
        return str(self.user)

    def clean(self):
        super().clean()
        # A new contact's user is there before it has an id.
        if not self.primary or not ContactProfile.user.is_cached(self) and not self.user_id:
            return
        others = ContactProfile.objects.for_org(self.user.organization).filter(primary=True)
        other = others.exclude(user=self.user_id).select_related("user").first()
        if other is not None:
            name = other.user.get_full_name() or other.user.email
            raise ValidationError({"primary": f"{name} is the primary contact already."})

    @classmethod
    def of(cls, user):
        return cls.objects.filter(user=user).first() or cls(user=user)


class Activity(models.Model):
    """Something done with a company, or a follow-up still to do."""

    TASK = "task"
    LOG_KINDS = [
        ("call", "Call"),
        ("meeting", "Meeting"),
        ("email", "Email"),
        ("note", "Note"),
    ]
    KIND_CHOICES = [*LOG_KINDS, (TASK, "Follow-up")]

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.CASCADE, related_name="crm_activities"
    )
    contact = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crm_activities",
    )
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    subject = models.CharField(max_length=200)
    body = models.TextField("details", blank=True, default="")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="crm_tasks",
    )
    due_at = models.DateTimeField("due", null=True)
    #: When it happened. Empty only for a follow-up that is still open.
    done_at = models.DateTimeField("when", null=True)
    reminded_at = models.DateTimeField(null=True, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        editable=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    class Meta:
        ordering = ["-done_at", "-pk"]
        verbose_name_plural = "activities"
        indexes = [
            models.Index(fields=["organization", "done_at"]),
            models.Index(fields=["done_at", "due_at"]),
        ]

    def __str__(self):
        return self.subject

    @property
    def is_task(self):
        return self.kind == self.TASK

    @property
    def overdue(self):
        return self.done_at is None and self.due_at is not None and self.due_at < timezone.now()
