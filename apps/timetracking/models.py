from decimal import ROUND_HALF_EVEN, Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


class BillingRate(models.Model):
    """What an hour of this person's work bills out at. Deliberately separate
    from PersonRate, which is internal wage cost, not billing."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="billing_rates"
    )
    hourly_rate = models.DecimalField(max_digits=10, decimal_places=2)
    effective_from = models.DateField()

    class Meta:
        ordering = ["-effective_from"]
        unique_together = [("user", "effective_from")]

    def __str__(self):
        return f"billing rate for {self.user} from {self.effective_from}"

    @classmethod
    def rate_for(cls, user, on_date):
        """The newest rate effective on or before ``on_date``, or None."""
        return cls.objects.filter(user=user, effective_from__lte=on_date).first()


class TimeEntry(models.Model):
    ticket = models.ForeignKey(
        "tickets.Ticket", on_delete=models.CASCADE, related_name="time_entries"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="time_entries"
    )
    message = models.ForeignKey(
        "tickets.TicketMessage",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="time_entries",
    )
    entry_date = models.DateField()
    minutes = models.PositiveIntegerField()
    billable = models.BooleanField(default=True)
    # Snapshot of the billing rate in effect at save time; later rate
    # changes never rewrite an existing entry.
    hourly_rate = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    note = models.CharField(max_length=255, blank=True, default="")
    # Timer plumbing (47.2); manual entries leave these null.
    started_at = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user"],
                # Manual entries have no started_at; only timers are "running".
                condition=models.Q(started_at__isnull=False, ended_at__isnull=True),
                name="one_running_timer_per_user",
            ),
        ]

    def __str__(self):
        return f"{self.minutes}m on #{self.ticket_id}"

    def save(self, *args, **kwargs):
        if self.hourly_rate is None and self.user_id and self.entry_date:
            rate = BillingRate.rate_for(self.user, self.entry_date)
            if rate is not None:
                self.hourly_rate = rate.hourly_rate
        super().save(*args, **kwargs)

    def clean(self):
        super().clean()
        if self.minutes is not None and not 1 <= self.minutes <= 1440:
            raise ValidationError({"minutes": "Minutes must be between 1 and 1440."})

    @property
    def amount(self):
        if not self.billable or self.hourly_rate is None:
            return Decimal("0.00")
        # Multiplied first: dividing first is inexact and can tip a half cent.
        return (self.minutes * self.hourly_rate / 60).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_EVEN
        )

    @property
    def is_running(self):
        return self.started_at is not None and self.ended_at is None
