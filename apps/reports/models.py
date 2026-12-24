import calendar
import uuid

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

from apps.tenancy.managers import TenantManager
from apps.tenancy.models import default_organization_id


class Report(models.Model):
    """A named, saved set of report cards over chosen sources and a range."""

    #: The ranges the builder offers.
    RANGES = (7, 14, 30, 90, 180, 365)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    name = models.CharField(max_length=120)
    description = models.TextField(blank=True, default="")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="reports",
    )
    shared = models.BooleanField(default=False)
    departments = models.ManyToManyField("accounts.Department", blank=True, related_name="+")
    projects = models.ManyToManyField("projects.Project", blank=True, related_name="+")
    saved_views = models.ManyToManyField("tickets.SavedView", blank=True, related_name="+")
    range_days = models.PositiveIntegerField(default=30)
    #: [{"kind", "chart"?, "title"?, "x_label"?, "y_label"?, "x"?, "y"?, "w"?, "h"?}]
    widgets = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    class Meta:
        ordering = ("name",)

    def __str__(self):
        return self.name


class ReportSchedule(models.Model):
    """A report emailed to chosen recipients on a cadence.

    ``recipients`` is the raw comma-separated list the owner typed; only the
    valid addresses in it are ever sent to. ``weekday`` is meaningful for the
    weekly cadence only, and uses Python's numbering (Monday is 0).
    """

    class Cadence(models.TextChoices):
        DAILY = "daily", "Daily"
        WEEKLY = "weekly", "Weekly"

    #: Who may be emailed on a schedule: a still-active agent or admin owner.
    OWNER_ROLES = ("agent", "admin")

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    report = models.ForeignKey(
        Report,
        on_delete=models.CASCADE,
        related_name="schedules",
    )
    recipients = models.TextField()
    cadence = models.CharField(max_length=8, choices=Cadence.choices, default=Cadence.DAILY)
    weekday = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(6)],
    )
    hour = models.PositiveSmallIntegerField(
        default=7,
        validators=[MinValueValidator(0), MaxValueValidator(23)],
    )
    active = models.BooleanField(default=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    next_run_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="created_report_schedules",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at",)

    def __str__(self):
        return f"{self.report_id} {self.cadence}@{self.hour:02d}"

    @property
    def weekday_name(self):
        """The day name for a weekly schedule, or "" when there is none."""
        if self.weekday is None or not 0 <= self.weekday <= 6:
            return ""
        return calendar.day_name[self.weekday]
