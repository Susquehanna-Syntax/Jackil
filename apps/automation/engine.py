"""Automation rule engine — evaluate conditions and apply actions on tickets.

Kept dependency-light and defensive: malformed rules never raise into the ticket
lifecycle, they just don't match / don't apply.

Each action goes through the same code the human-facing paths use, so a rule
cannot leave a ticket in a state an agent could not have produced: status
changes carry their ``closed_at`` and signals, an assignment
lands where the UI reads assignees.
"""

import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Count, F, Q
from django.utils import timezone

from apps.tenancy.access import approvers_of, staff_of

from . import outgoing

logger = logging.getLogger(__name__)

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
ACTION_TYPES = [
    "set_priority",
    "set_status",
    "add_tag",
    "assign",
    "assign_group",
    "add_note",
    "request_approval",
    *outgoing.TYPES,
]

# Statuses in which an agent still has work to do on a ticket: they count as
# load, and the timer sweep visits them. It visits resolved tickets only for
# rules that ask for that status, and closed ones never.
WORKING_STATUSES = ["open", "in_progress", "pending", "awaiting_approval"]


def _get_field(ticket, field):
    if field == "department":
        return ticket.department.name if ticket.department_id else ""
    if field == "hours_in_status":
        if not ticket.status_changed_at:
            return None
        return (timezone.now() - ticket.status_changed_at).total_seconds() / 3600
    if field == "assigned":
        return "true" if ticket.assigned_to_id else "false"
    return getattr(ticket, field, "")


def _check_tags(ticket, op, value):
    """Compare tags as a set: their order and spacing mean nothing."""
    from apps.tickets.models import tag_names

    tags, wanted = set(ticket.tag_list), set(tag_names(value))
    if op == "eq":
        return tags == wanted
    if op == "ne":
        return tags != wanted
    if op == "contains":
        return all(any(part in tag for tag in tags) for part in wanted)
    return False


def _check_condition(ticket, cond):
    try:
        field = cond["field"]
        op = cond.get("op", "eq")
        value = cond.get("value", "")
    except (TypeError, KeyError):
        return False
    if field == "tags":
        return _check_tags(ticket, op, value)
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


def _pick_member(group, candidates, ticket):
    """The member an assignment goes to; moves the round-robin cursor."""
    if group.strategy == "least_loaded":
        from apps.tickets.models import Ticket

        loads = dict(
            Ticket.objects.filter(assigned_to__in=candidates, status__in=WORKING_STATUSES)
            .exclude(pk=ticket.pk)
            # Ticket's default ordering would be folded into the GROUP BY.
            .order_by()
            .values_list("assigned_to")
            .annotate(n=Count("id"))
        )
        # Ties go to the lowest pk so the pick is deterministic.
        return min(candidates, key=lambda user: (loads.get(user.pk, 0), user.pk))
    index = group.last_index % len(candidates)
    group.last_index = (index + 1) % len(candidates)
    group.save(update_fields=["last_index"])
    return candidates[index]


def _assign_from_group(ticket, group_pk, actor):
    """Give the ticket to one member of an assignment group (#51) and return
    that member, or None when there is nobody to give it to.

    The assignment is saved before the group's lock is released, so tickets
    arriving together each see the one before in the cursor and the load. The
    ticket is locked first, the order the timer sweep takes them in too.
    """
    from apps.tickets.models import Ticket
    from apps.tickets.services import record_system_event

    from .models import AssignmentGroup

    try:
        group_pk = int(group_pk)
    except (TypeError, ValueError):
        return None
    with transaction.atomic():
        Ticket.objects.select_for_update().filter(pk=ticket.pk).order_by().values_list("pk").first()
        group = (
            AssignmentGroup.objects.select_for_update()
            .filter(pk=group_pk, organization_id=ticket.organization_id)
            .first()
        )
        if group is None:
            return None
        candidates = list(
            staff_of(ticket.organization)
            .filter(assignment_groups=group, is_active=True)
            .order_by("pk")
        )
        if not candidates:
            record_system_event(ticket, actor, f"No agent available in {group.name}.")
            return None
        agent = _pick_member(group, candidates, ticket)
        ticket.assigned_to = agent
        ticket.save(update_fields=["assigned_to"])
        record_system_event(
            ticket, actor, f"Assigned to {agent.get_full_name() or agent.username}."
        )
        return agent


def _request_approval(ticket, value, actor):
    """Ask the people named in a rule, by id or username, to approve the ticket.
    Each is asked once per ticket: their answer changes its status, which may
    set the same rule off again."""
    from apps.tickets.approvals import request_approval
    from apps.tickets.services import record_system_event

    named = value if isinstance(value, list) else str(value).split(",")
    named = {str(name).strip() for name in named} - {""}
    ids = {int(name) for name in named if name.isdecimal() and len(name) < 19}
    possible = approvers_of(ticket.organization)
    people = list(possible.filter(Q(pk__in=ids) | Q(username__in=named)))
    known = {str(person.pk) for person in people} | {person.username for person in people}
    if unknown := sorted(named - known):
        record_system_event(ticket, actor, f"Cannot approve tickets: {', '.join(unknown)}")
    asked = set(ticket.approvals.values_list("approver", flat=True))
    people = [person for person in people if person.pk not in asked]
    return bool(people) and bool(request_approval(ticket, people, actor))


def apply_actions(rule, ticket, actor=None):
    """Apply a rule's actions to a ticket. Returns the list of applied action
    types. Saves the ticket and records system events for visible changes."""
    from apps.tickets.models import Tag
    from apps.tickets.services import (
        change_status_and_priority,
        record_event,
        record_system_event,
    )

    actions = rule.actions if isinstance(rule.actions, list) else []
    applied = []
    changed_fields = []
    changes = []  # (field, old, new), recorded once the ticket is saved
    assign_targets = {}
    sending = []
    for act in actions:
        if not isinstance(act, dict):
            continue
        atype = act.get("type")
        value = act.get("value", "")
        if atype == "set_priority" and value in ("critical", "high", "medium", "low"):
            # The service tells the SLA clock and writes the history.
            change_status_and_priority(ticket, actor, priority=value, automated=True)
            applied.append(atype)
        elif atype == "set_status":
            if _set_status(ticket, actor, value):
                applied.append(atype)
        elif atype == "add_tag" and value:
            ticket.tags.add(*Tag.from_text(value))
            applied.append(atype)
        elif atype == "assign" and value:
            agent = staff_of(ticket.organization).filter(pk=value).first()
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
        elif atype == "assign_group" and value:
            previous = ticket.assigned_to
            agent = _assign_from_group(ticket, value, actor)
            if agent:
                if previous != agent:
                    before = previous.username if previous else ""
                    changes.append(("assigned_to", before, agent.username))
                applied.append(atype)
                assign_targets[agent.pk] = agent
        elif atype == "add_note" and value:
            record_system_event(ticket, actor, f"Automation note: {value}")
            applied.append(atype)
        elif atype == "request_approval" and value:
            if _request_approval(ticket, value, actor):
                applied.append(atype)
        elif atype in outgoing.TYPES:
            sending.append((atype, value))
    if changed_fields:
        ticket.save(update_fields=list(set(changed_fields)))
    for field, old, new in changes:
        record_event(ticket, None, "automation", field, old, new)
    if assign_targets:
        # M2M writes need the row saved first.
        from apps.notifications.email import email_assigned
        from apps.notifications.service import notify

        agents = list(assign_targets.values())
        ticket.assigned_users.add(*agents)
        for agent in agents:
            notify(agent, f'You were assigned to "{ticket.title}"', actor=actor, ticket=ticket)
        email_assigned(ticket, agents, actor)
    # Last, so they tell of the ticket as the whole rule left it.
    for atype, value in sending:
        if outgoing.run(atype, value, ticket, actor):
            applied.append(atype)
    return applied


def run_rules(ticket, event, actor=None):
    """Run the active rules of the ticket's organization for ``event``. Returns the count
    of rules that matched and applied. Never raises."""
    from .models import AutomationRule

    matched = 0
    try:
        own = AutomationRule.objects.filter(organization=ticket.organization_id)
        rules = list(own.filter(is_active=True, trigger=event))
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


def _sweep_statuses(rule):
    conds = rule.conditions if isinstance(rule.conditions, list) else []
    for cond in conds:
        if (
            isinstance(cond, dict)
            and cond.get("field") == "status"
            and cond.get("op", "eq") == "eq"
            and str(cond.get("value", "")).lower() == "resolved"
        ):
            return ["resolved"]
    return WORKING_STATUSES


def _is_due(rule, ticket, fired_at):
    """Whether a timer rule that last fired at ``fired_at`` (None: never) may
    fire on this ticket. A new status starts over, so a ticket that is reopened
    and resolved again is closed again."""
    if fired_at is None:
        return True
    if ticket.status_changed_at and ticket.status_changed_at > fired_at:
        return True
    # A repeat with no interval is not a repeat: it would fire on every pass.
    if not rule.repeat or not rule.repeat_every_hours:
        return False
    return fired_at <= timezone.now() - timedelta(hours=rule.repeat_every_hours)


def _fire_timer(rule, ticket_pk):
    """Fire one rule on one ticket, all or nothing. The ticket is read again
    under a lock: an agent may have changed it since the sweep listed it, and
    another sweep may have been here first."""
    from apps.tickets.models import Ticket

    from .models import AutomationFiring, AutomationRule

    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().filter(pk=ticket_pk).first()
        if ticket is None or ticket.status not in _sweep_statuses(rule):
            return False
        firing = AutomationFiring.objects.filter(rule=rule, ticket=ticket).first()
        if not _is_due(rule, ticket, firing and firing.fired_at) or not rule_matches(rule, ticket):
            return False
        apply_actions(rule, ticket)
        # Taken after the actions: a status the rule itself set is not a new one.
        now = timezone.now()
        AutomationFiring.objects.update_or_create(
            rule=rule, ticket=ticket, defaults={"fired_at": now}
        )
        AutomationRule.objects.filter(pk=rule.pk).update(
            last_run_at=now, run_count=F("run_count") + 1
        )
    return True


def run_automation_timers():
    """Run the active ``on_timer`` rules over waiting tickets (#51). Returns the
    number of firings. A rule that fails on a ticket changes nothing there and
    does not stop the others."""
    from apps.tickets.models import Ticket

    from .models import AutomationFiring, AutomationRule

    fired = 0
    for rule in AutomationRule.objects.filter(is_active=True, trigger="on_timer"):
        last = dict(AutomationFiring.objects.filter(rule=rule).values_list("ticket_id", "fired_at"))
        tickets = Ticket.objects.filter(
            status__in=_sweep_statuses(rule), organization_id=rule.organization_id
        ).select_related("department")
        for ticket in tickets.iterator(chunk_size=500):
            if not _is_due(rule, ticket, last.get(ticket.pk)) or not rule_matches(rule, ticket):
                continue
            try:
                fired += _fire_timer(rule, ticket.pk)
            except Exception:
                logger.exception("timer rule %s failed on ticket %s", rule.pk, ticket.pk)
    return fired
