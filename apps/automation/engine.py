"""Automation rule engine — evaluate conditions and apply actions on tickets.

Kept dependency-light and defensive: malformed rules never raise into the ticket
lifecycle, they just don't match / don't apply.
"""

from datetime import timedelta

from django.db.models import F
from django.utils import timezone

# Fields a condition may read off a ticket.
CONDITION_FIELDS = [
    "priority",
    "status",
    "source",
    "title",
    "description",
    "tags",
    "department",
    "hours_in_status",
    "assigned",
]

# Action types a rule may apply.
ACTION_TYPES = ["set_priority", "set_status", "add_tag", "assign", "add_note"]

# Statuses the timer sweep visits; resolved only when a rule's conditions ask
# for it explicitly (auto-close after resolved, and pending too per #51).
SWEEP_STATUSES = ["open", "in_progress", "pending"]


def _get_field(ticket, field):
    if field == "department":
        return ticket.department.name if ticket.department_id else ""
    if field == "hours_in_status":
        if not ticket.status_changed_at:
            return None
        return (timezone.now() - ticket.status_changed_at).total_seconds() / 3600.0
    if field == "assigned":
        return "true" if ticket.assigned_to_id else "false"
    return getattr(ticket, field, "")


def _check_condition(ticket, cond):
    try:
        field = cond["field"]
        op = cond.get("op", "eq")
        value = cond.get("value", "")
    except (TypeError, KeyError):
        return False
    actual = _get_field(ticket, field)
    if op in ("gte", "lt"):
        try:
            left, right = float(actual), float(value)
        except (TypeError, ValueError):
            return False
        return left >= right if op == "gte" else left < right
    actual = str(actual or "")
    value = str(value or "")
    if op == "eq":
        return actual.lower() == value.lower()
    if op == "ne":
        return actual.lower() != value.lower()
    if op == "contains":
        return value.lower() in actual.lower()
    return False


def rule_matches(rule, ticket):
    """All conditions must pass (an empty condition list always matches)."""
    conds = rule.conditions if isinstance(rule.conditions, list) else []
    return all(_check_condition(ticket, c) for c in conds)


def apply_actions(rule, ticket, actor=None):
    """Apply a rule's actions to a ticket. Returns the list of applied action
    types. Saves the ticket and records system events for visible changes."""
    from apps.tickets.services import record_system_event

    actions = rule.actions if isinstance(rule.actions, list) else []
    applied = []
    changed_fields = []
    for act in actions:
        if not isinstance(act, dict):
            continue
        atype = act.get("type")
        value = act.get("value", "")
        if atype == "set_priority" and value in ("critical", "high", "medium", "low"):
            ticket.priority = value
            changed_fields.append("priority")
            applied.append(atype)
        elif atype == "set_status" and value in (
            "open",
            "in_progress",
            "pending",
            "resolved",
            "closed",
        ):
            ticket.status = value
            changed_fields.append("status")
            applied.append(atype)
        elif atype == "add_tag" and value:
            tags = [t.strip() for t in (ticket.tags or "").split(",") if t.strip()]
            if value not in tags:
                tags.append(value)
                ticket.tags = ", ".join(tags)
                changed_fields.append("tags")
            applied.append(atype)
        elif atype == "assign" and value:
            from apps.accounts.models import User

            agent = User.objects.filter(pk=value, role__in=["agent", "admin"]).first()
            if agent:
                ticket.assigned_to = agent
                changed_fields.append("assigned_to")
                applied.append(atype)
        elif atype == "add_note" and value:
            record_system_event(ticket, actor, f"Automation note: {value}")
            applied.append(atype)
    if changed_fields:
        ticket.save(update_fields=list(set(changed_fields)))
    return applied


def run_rules(ticket, event, actor=None):
    """Run all active rules for ``event`` against ``ticket``. Returns the count
    of rules that matched and applied. Never raises."""
    from .models import AutomationRule

    matched = 0
    try:
        rules = AutomationRule.objects.filter(is_active=True, trigger=event)
    except Exception:
        return 0
    for rule in rules:
        try:
            if rule_matches(rule, ticket):
                applied = apply_actions(rule, ticket, actor=actor)
                if applied:
                    matched += 1
                    AutomationRule.objects.filter(pk=rule.pk).update(
                        last_run_at=timezone.now(), run_count=rule.run_count + 1
                    )
        except Exception:
            continue
    return matched


def _rule_sweep_statuses(rule):
    statuses = list(SWEEP_STATUSES)
    conds = rule.conditions if isinstance(rule.conditions, list) else []
    for cond in conds:
        if (
            isinstance(cond, dict)
            and cond.get("field") == "status"
            and cond.get("op", "eq") == "eq"
            and str(cond.get("value", "")).lower() == "resolved"
        ):
            statuses.append("resolved")
            break
    return statuses


def _ready_to_refire(rule, firing):
    # A repeat with no interval is not a repeat: refiring on every scheduler
    # pass would add a note (or more) to the ticket every minute.
    if not rule.repeat or not rule.repeat_every_hours:
        return False
    return firing.fired_at <= timezone.now() - timedelta(hours=rule.repeat_every_hours)


def run_automation_timers():
    """Sweep active ``on_timer`` rules over waiting tickets (issue #51).

    A rule fires once per ticket; a ``repeat`` rule refires once
    ``repeat_every_hours`` have passed since its last firing. Returns the
    number of firings. Never raises.
    """
    from apps.tickets.models import Ticket

    from .models import AutomationFiring, AutomationRule

    fired = 0
    try:
        rules = AutomationRule.objects.filter(is_active=True, trigger="on_timer")
    except Exception:
        return 0
    for rule in rules:
        for ticket in Ticket.objects.filter(status__in=_rule_sweep_statuses(rule)):
            try:
                if not rule_matches(rule, ticket):
                    continue
                firing = AutomationFiring.objects.filter(rule=rule, ticket=ticket).first()
                if firing and not _ready_to_refire(rule, firing):
                    continue
                apply_actions(rule, ticket)
                now = timezone.now()
                if firing:
                    firing.fired_at = now
                    firing.save(update_fields=["fired_at"])
                else:
                    AutomationFiring.objects.create(rule=rule, ticket=ticket, fired_at=now)
                fired += 1
                AutomationRule.objects.filter(pk=rule.pk).update(
                    last_run_at=now, run_count=F("run_count") + 1
                )
            except Exception:
                continue
    return fired
