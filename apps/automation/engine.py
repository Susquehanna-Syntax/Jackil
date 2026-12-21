"""Automation rule engine — evaluate conditions and apply actions on tickets.

Kept dependency-light and defensive: malformed rules never raise into the ticket
lifecycle, they just don't match / don't apply.

Each action goes through the same code the human-facing paths use, so a rule
cannot leave a ticket in a state an agent could not have produced: status
changes carry their ``closed_at`` and signals, tags stay readable, an assignment
lands where the UI reads assignees.
"""

from django.db.models import F
from django.utils import timezone

# Fields a condition may read off a ticket.
CONDITION_FIELDS = ["priority", "status", "source", "title", "description", "tags", "department"]

# Action types a rule may apply.
ACTION_TYPES = ["set_priority", "set_status", "add_tag", "assign", "add_note"]


def _get_field(ticket, field):
    if field == "department":
        return ticket.department.name if ticket.department_id else ""
    return getattr(ticket, field, "")


def _check_condition(ticket, cond):
    try:
        field = cond["field"]
        op = cond.get("op", "eq")
        value = cond.get("value", "")
    except (TypeError, KeyError):
        return False
    actual = str(_get_field(ticket, field) or "")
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


def _split_tags(raw):
    """One tag per comma-separated part of *raw*. ``Ticket.tags`` is a
    comma-joined string, so a value containing a comma can only ever be read
    back as the parts it already splits into (#15)."""
    return [tag.strip() for tag in str(raw).split(",") if tag.strip()]


def _add_tags(ticket, value):
    """Merge *value* into the ticket's tags, one tag per comma-separated part."""
    tags = _split_tags(ticket.tags or "")
    additions = [tag for tag in _split_tags(value) if tag not in tags]
    if not additions:
        return False
    ticket.tags = ", ".join([*tags, *additions])
    return True


def _set_status(ticket, actor, value):
    """Change the status through ``apps.tickets.services``, which is where every
    other path changes it: closed_at follows the transition and
    ``ticket_status_changed`` fires after the save, so the SLA clock pauses or
    resumes and the change lands in the audit trail. An unknown status is not
    applied."""
    from apps.tickets.services import change_status_and_priority

    try:
        status_changed, _ = change_status_and_priority(ticket, actor, status=value, automated=True)
    except ValueError:
        return False
    return status_changed


def apply_actions(rule, ticket, actor=None):
    """Apply a rule's actions to a ticket. Returns the list of applied action
    types. Saves the ticket and records system events for visible changes."""
    from apps.tickets.services import record_event, record_system_event

    actions = rule.actions if isinstance(rule.actions, list) else []
    applied = []
    changed_fields = []
    changes = []  # (field, old, new), recorded once the ticket is saved
    assign_targets = {}
    for act in actions:
        if not isinstance(act, dict):
            continue
        atype = act.get("type")
        value = act.get("value", "")
        if atype == "set_priority" and value in ("critical", "high", "medium", "low"):
            if ticket.priority != value:
                changes.append(("priority", ticket.priority, value))
            ticket.priority = value
            changed_fields.append("priority")
            applied.append(atype)
        elif atype == "set_status":
            if _set_status(ticket, actor, value):
                applied.append(atype)
        elif atype == "add_tag" and value:
            if _add_tags(ticket, value):
                changed_fields.append("tags")
            applied.append(atype)
        elif atype == "assign" and value:
            from apps.accounts.models import User

            agent = User.objects.filter(pk=value, role__in=["agent", "admin"]).first()
            if agent:
                # assigned_users is what the header and the ticket lists render;
                # assigned_to stays the lead for filters and load reports.
                if ticket.assigned_to_id != agent.pk:
                    before = ticket.assigned_to.username if ticket.assigned_to else ""
                    changes.append(("assigned_to", before, agent.username))
                ticket.assigned_to = agent
                changed_fields.append("assigned_to")
                applied.append(atype)
                assign_targets[agent.pk] = agent
        elif atype == "add_note" and value:
            record_system_event(ticket, actor, f"Automation note: {value}")
            applied.append(atype)
    if changed_fields:
        ticket.save(update_fields=list(set(changed_fields)))
    for field, old, new in changes:
        record_event(ticket, None, "automation", field, old, new)
    if assign_targets:
        # M2M writes need the row saved first.
        from apps.notifications.service import notify

        agents = list(assign_targets.values())
        ticket.assigned_users.add(*agents)
        for agent in agents:
            notify(agent, f'You were assigned to "{ticket.title}"', actor=actor, ticket=ticket)
    return applied


def run_rules(ticket, event, actor=None):
    """Run all active rules for ``event`` against ``ticket``. Returns the count
    of rules that matched and applied. Never raises."""
    from .models import AutomationRule

    matched = 0
    try:
        rules = list(AutomationRule.objects.filter(is_active=True, trigger=event))
    except Exception:
        return 0
    for rule in rules:
        try:
            if rule_matches(rule, ticket):
                applied = apply_actions(rule, ticket, actor=actor)
                if applied:
                    matched += 1
                    # F(), not rule.run_count + 1: the counter is bumped from the
                    # row's own value, so a pass that started earlier cannot
                    # write its stale count over this one's.
                    AutomationRule.objects.filter(pk=rule.pk).update(
                        last_run_at=timezone.now(), run_count=F("run_count") + 1
                    )
        except Exception:
            continue
    return matched
