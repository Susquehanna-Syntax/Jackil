from django.db import models


class Macro(models.Model):
    """A canned response agents can insert into a reply."""

    name = models.CharField(max_length=120)
    body = models.TextField()
    created_by = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, blank=True
    )
    is_shared = models.BooleanField(default=True, help_text="Available to all agents.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class AutomationRule(models.Model):
    """A trigger→conditions→actions rule applied to tickets on events.

    ``conditions`` is a JSON list of ``{"field", "op", "value"}`` (all must
    match). ``actions`` is a JSON list of ``{"type", "value"}``.
    """

    TRIGGER_CHOICES = [
        ("on_create", "Ticket created"),
        ("on_reply", "Reply added"),
        ("on_status_change", "Status changed"),
        ("on_timer", "Time-based (sweep)"),
    ]

    name = models.CharField(max_length=120)
    trigger = models.CharField(max_length=20, choices=TRIGGER_CHOICES, default="on_create")
    conditions = models.JSONField(default=list, blank=True)
    actions = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0)
    # Timer rules only. A repeating rule refires once repeat_every_hours has
    # passed since its last firing; one-shot rules fire once per ticket.
    repeat = models.BooleanField(default=False)
    repeat_every_hours = models.PositiveIntegerField(null=True, blank=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    run_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.name


class AutomationFiring(models.Model):
    """Record that a time-based rule fired on a ticket. One row per rule and
    ticket (one-shot rules never refire); repeating rules update ``fired_at``
    when their interval elapses."""

    rule = models.ForeignKey(AutomationRule, on_delete=models.CASCADE, related_name="firings")
    ticket = models.ForeignKey(
        "tickets.Ticket", on_delete=models.CASCADE, related_name="automation_firings"
    )
    fired_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["rule", "ticket"], name="automation_firing_rule_ticket_uniq"
            ),
        ]

    def __str__(self):
        return f"{self.rule_id} fired on #{self.ticket_id} at {self.fired_at}"
