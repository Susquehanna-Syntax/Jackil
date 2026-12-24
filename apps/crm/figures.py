"""The CRM's numbers for dashboards and reports.

Each is about the companies the reader works for, so two people can read one
report and see different amounts. Whether they see any is asked before, by
``crm_figures_for``. Amounts are Decimal until the last step."""

from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db.models import Count, Q, Sum
from django.urls import reverse
from django.utils import timezone

from apps.tenancy.models import Organization
from apps.tickets.models import Ticket
from apps.tickets.services import CLOSED_STATUSES
from apps.timetracking.reports import entries_between

from .access import companies_of
from .contracts import month_of, next_month, usage
from .invoices import aging
from .models import Contract, Deal, Invoice, Payment, Stage
from .numbers import cents
from .templatetags.crm_tags import money

WIN_RATE_DAYS = 90
TOP = 10


def _of(user, model):
    return model.objects.filter(organization__in=companies_of(user))


def _payments(user, start, end):
    """Money that came in from *start* to *end*. A credit note is no money."""
    rows = Payment.objects.filter(
        invoice__organization__in=companies_of(user), date__range=(start, end)
    )
    return rows.exclude(method=Payment.CREDIT)


def _paid_by_client(user, start, end):
    """``[(company name, amount)]``, the largest first."""
    rows = _payments(user, start, end).order_by().values_list("invoice__organization__name")
    paid = rows.annotate(sum=Sum("amount"))
    # Rows are (client, sum): the biggest sum first, then by name.
    return sorted(paid, key=lambda row: (-row[1], row[0].casefold()))


def _closed(user, start, end):
    rows = _of(user, Deal).filter(closed_at__date__range=(start, end))
    return rows.exclude(stage__kind=Stage.OPEN)


def _running(user):
    today = timezone.localdate()
    rows = _of(user, Contract).filter(status=Contract.ACTIVE, start__lte=today)
    # One that ended is only marked when the reminders run.
    return rows.filter(Q(end=None) | Q(end__gte=today) | Q(renews_for__isnull=False))


def _counted(number, name):
    return f"{number} {name}{'' if number == 1 else 's'}"


def _amount(label, amount, sub, **data):
    return {
        "value": round(amount),
        "label": f"{label} ({settings.CRM_CURRENCY})",
        "sub": sub,
        "tone": "info",
    } | data


# ---- dashboard widgets


def pipeline(user):
    worth = {"One-time": [Decimal(0)] * 2, "Monthly": [Decimal(0)] * 2}
    for deal in _of(user, Deal).filter(stage__kind=Stage.OPEN).select_related("stage"):
        for row, amount in (("One-time", deal.amount_one_time), ("Monthly", deal.amount_monthly)):
            worth[row][0] += amount
            worth[row][1] += amount * deal.stage.probability / 100
    rows = [[name, money(full), money(cents(likely))] for name, (full, likely) in worth.items()]
    return {"columns": ["Open deals", "In full", "Weighted"], "rows": rows}


def win_rate(user):
    today = timezone.localdate()
    closed = _closed(user, today - timedelta(days=WIN_RATE_DAYS - 1), today)
    won = closed.filter(stage__kind=Stage.WON).count()
    lost = closed.count() - won
    return {
        "value": round(won * 100 / (won + lost), 1) if won or lost else None,
        "label": f"Won in the last {WIN_RATE_DAYS} days",
        "sub": f"{won} won, {lost} lost",
        "tone": "info" if won or lost else "muted",
    }


def recurring(user):
    contracts = list(_running(user).prefetch_related("lines"))
    total = sum((c.monthly_fee for c in contracts), Decimal(0))
    total += sum((line.net for c in contracts for line in c.lines.all()), Decimal(0))
    return _amount("Recurring every month", total, _counted(len(contracts), "running contract"))


def received(user):
    today = timezone.localdate()
    found = _payments(user, month_of(today), today)
    total = found.aggregate(sum=Sum("amount"))["sum"] or Decimal(0)
    count = found.filter(amount__gt=0).count()
    return _amount("Received this month", total, _counted(count, "payment"))


def overdue(user):
    rows = _of(user, Invoice).filter(status=Invoice.SENT, due_date__lt=timezone.localdate())
    owed = [invoice.balance for invoice in rows.defer("pdf")]
    return _amount(
        "Overdue",
        sum(owed, Decimal(0)),
        _counted(len(owed), "invoice"),
        tone="bad" if owed else "ok",
        href=reverse("crm:receivables"),
    )


def top_clients(user):
    today = timezone.localdate()
    paid = _paid_by_client(user, today - timedelta(days=364), today)
    rows = [[name, money(amount)] for name, amount in paid if amount > 0]
    return {"columns": ["Client", "Paid in 12 months"], "rows": rows[:TOP]}


def utilization(user):
    """Work for the consultancy itself counts as logged, and is rarely billable."""
    today = timezone.localdate()
    organizations = [Organization.default(), *companies_of(user)]
    # person -> [minutes, billable minutes]
    logged = defaultdict(lambda: [0, 0])
    for entry in entries_between(month_of(today), today, organizations):
        minutes = logged[entry.user]
        minutes[0] += entry.minutes
        minutes[1] += entry.minutes if entry.billable else 0
    rows = [
        [
            person.get_full_name() or person.username,
            round(total / 60, 1),
            round(billable / 60, 1),
            f"{billable * 100 / total:.0f}%" if total else "",
        ]
        for person, (total, billable) in logged.items()
    ]
    # The most billable hours first, then by name.
    rows.sort(key=lambda row: (-row[2], row[0].casefold()))
    return {"columns": ["Person", "Hours", "Billable", "Share"], "rows": rows}


# ---- report cards


def _by_month(rows):
    """Sums per month of ``(day, amount)`` rows."""
    sums = defaultdict(Decimal)
    for day, amount in rows:
        sums[month_of(day)] += amount
    return sums


def revenue_by_month(user, start, end):
    start = month_of(start)
    sent = _of(user, Invoice).filter(issue_date__range=(start, end))
    sent = sent.exclude(status__in=(Invoice.DRAFT, Invoice.VOID)).defer("pdf")
    invoiced = _by_month(
        (row.issue_date, -row.total if row.credit_of_id else row.total) for row in sent
    )
    paid = _by_month(_payments(user, start, end).values_list("date", "amount"))
    months = [start]
    while next_month(months[-1]) <= end:
        months.append(next_month(months[-1]))
    return [f"{month:%Y-%m}" for month in months], [
        (name, [float(sums[month]) if month in sums else None for month in months])
        for name, sums in (("Invoiced", invoiced), ("Received", paid))
    ]


def tickets_by_client(user, start, end):
    """Tickets each client opened and had closed in the window, and has open now.

    The busiest first; a client with none of the three is left out."""
    count = {
        "created": Q(created_at__date__range=(start, end)),
        "resolved": Q(status__in=CLOSED_STATUSES, closed_at__date__range=(start, end)),
        "open_now": ~Q(status__in=CLOSED_STATUSES),
    }
    clients = (
        _of(user, Ticket)
        .order_by()
        .values("organization__name")
        .annotate(**{name: Count("pk", filter=which) for name, which in count.items()})
    )
    rows = [row for row in clients if any(row[name] for name in count)]
    # The most new tickets first, then by name.
    rows.sort(key=lambda row: (-row["created"], row["organization__name"].casefold()))
    return [row["organization__name"] for row in rows], [
        ("Created", [row["created"] for row in rows]),
        ("Resolved", [row["resolved"] for row in rows]),
        ("Open now", [row["open_now"] for row in rows]),
    ]


def revenue_by_client(user, start, end):
    return [(name, float(amount)) for name, amount in _paid_by_client(user, start, end)]


def deals_by_source(user, start, end):
    # source -> [won, lost]
    counts = defaultdict(lambda: [0, 0])
    for source, kind in _closed(user, start, end).values_list("source", "stage__kind"):
        counts[source][0 if kind == Stage.WON else 1] += 1
    names = [(value, label) for value, label in Deal.SOURCE_CHOICES if value in counts]
    return [label for _, label in names], [
        ("Won", [counts[value][0] for value, _ in names]),
        ("Lost", [counts[value][1] for value, _ in names]),
    ]


def contract_hours(user, start=None, end=None):
    rows = _running(user).filter(kind__in=Contract.HOURS).select_related("organization")
    contracts = [(c, usage(c)) for c in rows.order_by("organization__name", "pk")]
    return [f"{c.organization.name} ({c.number})" for c, _ in contracts], [
        ("Used", [round(now.used / 60, 2) for _, now in contracts]),
        ("Agreed", [round(float(now.total) / 60, 2) for _, now in contracts]),
    ]


def owed_by_age(user, start=None, end=None):
    names, rows, _ = aging(_of(user, Invoice))
    return [row["company"].name for row in rows], [
        (name, [float(row["amounts"][n]) for row in rows]) for n, name in enumerate(names)
    ]
