"""Billing totals for the staff time report (issue #47)."""

from decimal import Decimal

from django.db.models import Q

from .models import TimeEntry

# group_by -> how an entry's group is labelled
GROUPINGS = {
    "agent": lambda entry: entry.user.username,
    "department": lambda entry: entry.ticket.department and entry.ticket.department.name,
    "billable": lambda entry: entry.billable,
    "organization": lambda entry: entry.ticket.organization.name,
}


def finished():
    """Every entry but the running timers, which have no time yet."""
    return TimeEntry.objects.filter(Q(started_at=None) | Q(ended_at__isnull=False))


def entries_between(start, end, organizations):
    """Finished entries dated in [start, end] on those organizations' tickets."""
    return (
        finished()
        .filter(entry_date__range=(start, end), ticket__organization__in=organizations)
        .select_related("user", "ticket__department", "ticket__organization")
        .order_by("entry_date", "pk")
    )


def totals(start, end, group_by, organizations):
    """``[{"group", "minutes", "amount"}]`` sorted by group, no group last.

    Added up from each entry's own ``amount``, so the page always agrees with
    the CSV to the cent; databases round half cents differently."""
    label = GROUPINGS[group_by]
    groups = {}
    for entry in entries_between(start, end, organizations).iterator():
        row = groups.setdefault(label(entry), {"minutes": 0, "amount": Decimal("0.00")})
        row["minutes"] += entry.minutes
        row["amount"] += entry.amount
    return [
        {"group": group, **groups[group]}
        for group in sorted(
            groups, key=lambda group: (group is None, "" if group is None else group)
        )
    ]
