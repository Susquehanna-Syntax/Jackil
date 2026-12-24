from django.db import models

from apps.tenancy.managers import TenantManager
from apps.tenancy.models import default_organization_id


class Macro(models.Model):
    """A canned response agents can insert into a reply."""

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    name = models.CharField(max_length=120)
    body = models.TextField()
    #: What sending it does to the ticket, as rows of AutomationRule.actions.
    actions = models.JSONField(default=list, blank=True)
    created_by = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, blank=True
    )
    is_shared = models.BooleanField(default=True, help_text="Available to all agents.")
    created_at = models.DateTimeField(auto_now_add=True)

    objects = TenantManager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class AutomationRule(models.Model):
    """A trigger→conditions→actions rule applied to tickets on events.

    ``conditions`` is a JSON list of ``{"field", "op", "value"}`` (all must
    match). ``actions`` is a JSON list of ``{"type", "value"}``;
    the value is text, or a dict for the types in ``outgoing.py``.
    """

    TRIGGER_CHOICES = [
        ("on_create", "Ticket created"),
        ("on_reply", "Reply added"),
        ("on_status_change", "Status changed"),
        ("on_timer", "Time-based (sweep)"),
    ]

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    name = models.CharField(max_length=120)
    trigger = models.CharField(max_length=20, choices=TRIGGER_CHOICES, default="on_create")
    conditions = models.JSONField(default=list, blank=True)
    actions = models.JSONField(default=list, blank=True)
    is_active = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0)
    # Timer rules only. A one-shot rule fires once each time a ticket enters a
    # status; a repeating one again every repeat_every_hours while it matches.
    repeat = models.BooleanField(default=False)
    repeat_every_hours = models.PositiveIntegerField(null=True, blank=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    run_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = TenantManager()

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return self.name


class AssignmentGroup(models.Model):
    """A pool of agents an automation rule hands tickets to (issue #51).

    ``last_index`` is the round-robin cursor: the index (in member pk order)
    the next assignment should use.
    """

    STRATEGY_CHOICES = [
        ("round_robin", "Round robin"),
        ("least_loaded", "Least loaded"),
    ]

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    name = models.CharField(max_length=120)
    strategy = models.CharField(max_length=20, choices=STRATEGY_CHOICES, default="round_robin")
    members = models.ManyToManyField("accounts.User", blank=True, related_name="assignment_groups")
    last_index = models.PositiveIntegerField(default=0, editable=False)

    objects = TenantManager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class AutomationFiring(models.Model):
    """When a timer rule last fired on a ticket: one row per rule and ticket."""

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
