from datetime import datetime, timedelta

from django.db.models import Q
from django.utils import timezone

from .models import BusinessSchedule, SLAPolicy


def add_working_minutes(start, minutes, schedule):
    """Return the datetime `minutes` working-minutes after `start`.

    With no schedule or a 24/7 schedule, this is plain elapsed time. With a
    business-hours schedule, only minutes inside workday windows on workdays
    count — and those windows belong to the schedule's own zone, so "09:00–17:00"
    is 09:00–17:00 where the help desk works rather than in UTC. The day
    arithmetic runs on local wall-clock time (a DST day loses or gains clock
    time but never a window) and the result is converted back."""
    if schedule is None or schedule.mode == "24_7":
        return start + timedelta(minutes=minutes)
    zone = schedule.zone()
    workdays = schedule.workday_set()
    remaining = float(minutes)
    cursor = start.astimezone(zone)
    guard = 0
    while remaining > 0 and guard < 100000:
        guard += 1
        day_start = _at_wall_time(cursor, schedule.workday_start, zone)
        day_end = _at_wall_time(cursor, schedule.workday_end, zone)
        if cursor.weekday() not in workdays or cursor >= day_end:
            cursor = _at_wall_time(_next_day(cursor), schedule.workday_start, zone)
            continue
        if cursor < day_start:
            cursor = day_start
        avail = (day_end - cursor).total_seconds() / 60.0
        if remaining <= avail:
            return _utc(cursor + timedelta(minutes=remaining))
        remaining -= avail
        cursor = _at_wall_time(_next_day(cursor), schedule.workday_start, zone)
    return _utc(cursor)


def _next_day(moment):
    """The next calendar day in `moment`'s zone, at its own midnight."""
    return (moment + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def _at_wall_time(moment, wall_time, zone):
    """`moment`'s date in `zone`, at `wall_time`, in that same zone. Stepping
    forward from midnight rather than reattaching a tzinfo keeps the result in
    the zone's current offset across a DST boundary."""
    midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight + timedelta(hours=wall_time.hour, minutes=wall_time.minute)


def _utc(moment):
    """Back to the storage timezone the rest of the app compares against."""
    return moment.astimezone(timezone.get_current_timezone())


def working_minutes_between(start, end, schedule):
    """Count the working minutes in ``[start, end)`` under ``schedule``.

    The inverse of :func:`add_working_minutes`: with no schedule or a 24/7
    schedule this is plain elapsed time; with a business-hours schedule only
    minutes inside workday windows on workdays count."""
    if schedule is None or schedule.mode == "24_7":
        return (end - start).total_seconds() / 60.0
    zone = schedule.zone()
    workdays = schedule.workday_set()
    total = 0.0
    day = start.astimezone(zone).date()
    guard = 0
    while guard < 100000:
        guard += 1
        day_start = datetime.combine(day, schedule.workday_start, tzinfo=zone)
        if day_start >= end:
            break
        day_end = datetime.combine(day, schedule.workday_end, tzinfo=zone)
        if day.weekday() in workdays:
            window_start = max(start, day_start)
            window_end = min(end, day_end)
            if window_end > window_start:
                total += (window_end - window_start).total_seconds() / 60.0
        day = day + timedelta(days=1)
    return total


# Ticket statuses during which the SLA clock is frozen.
PAUSED_STATUSES = {"pending"}


def applicable_policy(ticket):
    """The active policy for the ticket: one naming both its organization and
    its department, else its organization, else its department, else the
    default. None when there is no active default either."""
    active = SLAPolicy.objects.filter(active=True)
    scoped = active.filter(
        Q(organization=ticket.organization_id) | Q(organization=None),
        Q(department=ticket.department_id) | Q(department=None),
    ).exclude(organization=None, department=None)

    def closeness(policy):
        return (policy.organization_id is not None, policy.department_id is not None, -policy.pk)

    return max(scoped, key=closeness, default=None) or active.filter(is_default=True).first()


def applicable_target(ticket):
    policy = applicable_policy(ticket)
    if policy is None:
        return None
    return policy.targets.filter(active=True, priority=ticket.priority).first()


def applicable_schedule(ticket):
    """The schedule of the ticket's policy, else the active one."""
    policy = applicable_policy(ticket)
    return (policy and policy.schedule) or BusinessSchedule.active()


def apply_sla(ticket, save=True):
    """Compute and set first_response_due / resolution_due from the ticket's
    priority target. No-op if there is no matching target.

    Any working time already banked in ``sla_paused_seconds`` is added back as
    working minutes so that a priority change recomputes the targets without
    discarding earned pause credit. Called on ticket creation and on every
    priority or department change."""
    target = applicable_target(ticket)
    if target is None:
        return False
    schedule = applicable_schedule(ticket)
    base = ticket.created_at or timezone.now()
    paused_minutes = (ticket.sla_paused_seconds or 0) / 60.0
    ticket.first_response_due = add_working_minutes(
        base, target.response_minutes + paused_minutes, schedule
    )
    ticket.resolution_due = add_working_minutes(
        base, target.resolution_minutes + paused_minutes, schedule
    )
    if save:
        ticket.save(update_fields=["first_response_due", "resolution_due"])
    return True


def _effective_now(ticket, now):
    """The clock reading to judge an open target against. While the ticket is
    paused it is frozen at the instant the pause began, so a ticket sitting in
    Pending never drifts into 'overdue'."""
    if ticket.sla_paused_at is not None:
        return min(now, ticket.sla_paused_at)
    return now


def pause_sla(ticket, when=None):
    """Freeze the SLA clock (called when a ticket enters a paused status).
    Idempotent and a no-op when the ticket has no SLA targets."""
    if ticket.sla_paused_at is not None:
        return False
    if ticket.first_response_due is None and ticket.resolution_due is None:
        return False
    ticket.sla_paused_at = when or timezone.now()
    ticket.save(update_fields=["sla_paused_at"])
    return True


def resume_sla(ticket, when=None):
    """Resume a paused clock: push the still-open due dates forward by the
    working minutes the pause covered, and bank them in sla_paused_seconds."""
    if ticket.sla_paused_at is None:
        return False
    now = when or timezone.now()
    schedule = applicable_schedule(ticket)
    # The pause only consumes the working minutes inside it; wall-clock spans
    # (a weekend, overnight) must not extend the due dates. The clamp keeps a
    # resume timestamp at or before the pause instant from moving due dates.
    paused_minutes = max(0.0, working_minutes_between(ticket.sla_paused_at, now, schedule))
    if ticket.first_response_due is not None and ticket.first_responded_at is None:
        ticket.first_response_due = add_working_minutes(
            ticket.first_response_due, paused_minutes, schedule
        )
    if ticket.resolution_due is not None and ticket.status not in ("resolved", "closed"):
        ticket.resolution_due = add_working_minutes(ticket.resolution_due, paused_minutes, schedule)
    ticket.sla_paused_seconds = (ticket.sla_paused_seconds or 0) + int(round(paused_minutes * 60))
    ticket.sla_paused_at = None
    ticket.save(
        update_fields=[
            "first_response_due",
            "resolution_due",
            "sla_paused_seconds",
            "sla_paused_at",
        ]
    )
    return True


def mark_first_response(ticket, when=None):
    """Record the first agent response time (idempotent)."""
    if ticket.first_responded_at is None:
        ticket.first_responded_at = when or timezone.now()
        ticket.save(update_fields=["first_responded_at"])
        return True
    return False


def response_status(ticket, now=None):
    """'none' | 'open' | 'overdue' | 'met' | 'breached'."""
    if ticket.first_response_due is None:
        return "none"
    if ticket.first_responded_at is not None:
        return "met" if ticket.first_responded_at <= ticket.first_response_due else "breached"
    now = _effective_now(ticket, now or timezone.now())
    return "overdue" if now > ticket.first_response_due else "open"


def resolution_status(ticket, now=None):
    if ticket.resolution_due is None:
        return "none"
    if ticket.status in ("resolved", "closed") and ticket.closed_at is not None:
        return "met" if ticket.closed_at <= ticket.resolution_due else "breached"
    now = _effective_now(ticket, now or timezone.now())
    return "overdue" if now > ticket.resolution_due else "open"


def check_and_flag_breaches(ticket, now=None):
    """Update the breach booleans from current status; return the list of
    kinds ('response'/'resolution') that are newly breached this call."""
    now = now or timezone.now()
    newly = []
    r = response_status(ticket, now)
    if r in ("overdue", "breached") and not ticket.response_breached:
        ticket.response_breached = True
        newly.append("response")
    res = resolution_status(ticket, now)
    if res in ("overdue", "breached") and not ticket.resolution_breached:
        ticket.resolution_breached = True
        newly.append("resolution")
    if newly:
        ticket.save(update_fields=["response_breached", "resolution_breached"])
    return newly


def escalate(ticket, kinds):
    """Record a system event for each newly-breached SLA kind. On a resolution
    breach, bump priority one level (low→medium→high→critical)."""
    from apps.tickets.services import record_event, record_system_event

    order = ["low", "medium", "high", "critical"]
    for kind in kinds:
        record_system_event(ticket, None, f"SLA {kind} target breached.")
        record_event(ticket, None, "sla", kind, "", "breached")
    if "resolution" in kinds and ticket.priority in order and ticket.priority != "critical":
        new_priority = order[order.index(ticket.priority) + 1]
        record_system_event(
            ticket,
            None,
            f"Auto-escalated priority {ticket.priority} → {new_priority} (SLA breach).",
        )
        record_event(ticket, None, "priority", "priority", ticket.priority, new_priority)
        ticket.priority = new_priority
        ticket.save(update_fields=["priority"])
