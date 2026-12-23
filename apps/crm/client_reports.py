"""Client reports: what happened on a client's tickets in a month, by email.

The numbers of a month are worked out once and stored, so the page always shows what
was sent. Everything in them is about that one client. An email shows no scripts and
no drawings, so its charts are tables with coloured cells.
"""

import logging
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from statistics import mean, median

from django.db import transaction
from django.db.models import Q, Sum
from django.db.models.functions import Lower
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.text import Truncator

from apps.accounts.models import User
from apps.inbox.email_service import is_own_inbox
from apps.inbox.models import Inbox
from apps.licensing import service as licensing
from apps.notifications.email import queue_mail
from apps.reports.widgets import QUERIES, REPORT_WIDGETS
from apps.sla.service import resolution_status
from apps.tenancy.addresses import mailed_url
from apps.tenancy.models import Organization
from apps.tickets.models import Ticket, TicketRating
from apps.timetracking.reports import entries_between
from config.features import feature_enabled

from . import contracts
from .models import ClientReport, ClientReportIssue, Contract, CrmSettings

logger = logging.getLogger("jackil.crm")

DONE = ("resolved", "closed")
#: The charts a client can get: about their tickets, never about our people or costs.
CHARTS = (
    "ticket_volume",
    "status_mix",
    "priority_mix",
    "backlog_age",
    "sla_compliance",
    "first_response_time",
    "resolution_time",
    "csat",
)
#: How a chart over days says its days in one number. The others are added up.
IN_ONE_NUMBER = {
    "sla_compliance": lambda days: f"{mean(days):.0f}%",
    "first_response_time": lambda days: length(median(days) * 60),
    "resolution_time": lambda days: length(median(days) * 60),
    "csat": lambda days: f"{mean(days):.1f} / 5",
}
#: What the highest column stands for, where that is not the highest day.
FULL_COLUMN = {"sla_compliance": 100, "csat": 5}
#: How many tickets a list names, and bars or lines a chart has. The rest is counted.
LISTED = 25
SHOWN = 8
#: The height of the highest column, in pixels.
TALLEST = 48


def usable_charts():
    """The charts to choose from, by name."""
    return {
        kind: REPORT_WIDGETS[kind] for kind in CHARTS if kind != "csat" or feature_enabled("csat")
    }


def length(minutes):
    """A stretch of time in words short enough for a table."""
    if minutes < 60:
        return f"{round(minutes)} min"
    if minutes < 48 * 60:
        return f"{minutes / 60:.1f} hours"
    return f"{minutes / 60 / 24:.1f} days"


# -- the month ---------------------------------------------------------------


def month_before(day: date) -> date:
    """The first day of the month before the one *day* is in."""
    return (day.replace(day=1) - timedelta(days=1)).replace(day=1)


def last_day(month: date) -> date:
    return month.replace(day=monthrange(month.year, month.month)[1])


def _midnight(day):
    return timezone.make_aware(datetime.combine(day, time.min))


def due_at(report, today):
    """When this month's, about the month before, goes out."""
    day = today.replace(day=report.day_of_month)
    return timezone.make_aware(datetime.combine(day, time(report.SEND_HOUR)))


def next_due(report, now=None):
    """When the next one goes out by itself, or None when it is turned off."""
    if not report.enabled:
        return None
    now = timezone.localtime(now)
    due = due_at(report, now.date())
    if due > now:
        return due
    return due_at(report, last_day(now.date().replace(day=1)) + timedelta(days=1))


# -- its numbers -------------------------------------------------------------


def gather(report, month):
    """The numbers of *report* over *month*, ready to be stored."""
    start, end = _midnight(month), _midnight(last_day(month) + timedelta(days=1))
    # What was merged is counted once, as the ticket it went into.
    tickets = Ticket.objects.for_org(report.organization).filter(merged_into=None)
    opened = tickets.filter(created_at__gte=start, created_at__lt=end)
    solved = tickets.filter(closed_at__gte=start, closed_at__lt=end, status__in=DONE)
    still_open = tickets.filter(created_at__lt=end).filter(
        Q(closed_at=None) | Q(closed_at__gte=end)
    )
    data = {"parts": [part for part in ClientReport.PARTS if part in report.parts]}
    if "tickets" in report.parts:
        data["tickets"] = {
            "opened": opened.count(),
            "solved": solved.count(),
            "open": still_open.count(),
        }
    if "speed" in report.parts:
        data["speed"] = _speed(opened, solved)
    if "hours" in report.parts:
        data["hours"] = _hours(report.organization, month)
    if "ratings" in report.parts:
        data["ratings"] = _ratings(report.organization, start, end)
    if "solved" in report.parts:
        data["solved"] = _named(solved.order_by("closed_at", "pk"), "closed_at")
    if "open" in report.parts:
        data["open"] = _named(still_open.order_by("created_at", "pk"), "created_at")
    data["charts"] = [
        _chart(kind, tickets, month) for kind in report.charts if kind in usable_charts()
    ]
    return data


def _speed(opened, solved):
    waits = [
        (answered - asked).total_seconds() / 60
        for asked, answered in opened.exclude(first_responded_at=None).values_list(
            "created_at", "first_responded_at"
        )
    ]
    kept = [resolution_status(ticket) == "met" for ticket in solved.exclude(resolution_due=None)]
    return {
        "first_answer": length(median(waits)) if waits else None,
        "on_time": round(100 * mean(kept)) if kept else None,
        "promised": len(kept),
    }


def _hours(organization, month):
    entries = entries_between(month, last_day(month), [organization.pk]).filter(billable=True)
    by_ticket = (
        entries.order_by()
        .values("ticket__key", "ticket__title")
        .annotate(minutes=Sum("minutes"))
        .order_by("-minutes", "ticket__key")
    )
    rows = [
        {"key": row["ticket__key"], "title": row["ticket__title"], "minutes": row["minutes"]}
        for row in by_ticket
    ]
    found = {
        "minutes": sum(row["minutes"] for row in rows),
        "rows": rows[:LISTED],
        "more": max(0, len(rows) - LISTED),
        "contract": None,
    }
    contract = _contract(organization, month)
    if contract:
        used = contracts.usage(contract, last_day(month))
        found["contract"] = {
            "title": contract.title,
            "block": contract.kind == Contract.BLOCK,
            "used": int(used.used),
            "total": int(used.total),
        }
    return found


def _contract(organization, month):
    """The contract its hours counted against that month. One at a time can."""
    return (
        Contract.objects.for_org(organization)
        .filter(kind__in=Contract.HOURS, start__lte=last_day(month))
        .exclude(activated_at=None)
        .filter(Q(end=None) | Q(end__gte=month))
        .order_by("-start")
        .first()
    )


def _ratings(organization, start, end):
    scores = TicketRating.objects.filter(
        organization=organization, created_at__gte=start, created_at__lt=end
    )
    scores = list(scores.values_list("score", flat=True)) if feature_enabled("csat") else []
    return {"count": len(scores), "average": round(mean(scores), 1) if scores else None}


def _named(tickets, day_field):
    """The first tickets by name with one of their days, and how many more there are."""
    total = tickets.count()
    rows = [
        {
            "key": ticket.display_key,
            "title": ticket.title,
            "day": timezone.localtime(getattr(ticket, day_field)).date().isoformat(),
            "status": ticket.get_status_display(),
        }
        for ticket in tickets[:LISTED]
    ]
    return {"rows": rows, "more": max(0, total - LISTED)}


def _chart(kind, tickets, month):
    entry = REPORT_WIDGETS[kind]
    found = QUERIES[kind](tickets, month, last_day(month))
    chart = {"kind": kind, "title": entry["title"]}
    if entry["family"] == "days":
        _, series = found
        return {**chart, "series": [[name, list(values)] for name, values in series]}
    return {**chart, "rows": [[str(label), number] for label, number in found]}


# -- the page and the email --------------------------------------------------


def drawing(chart):
    """What the page shows of a stored chart: ``lines``, a row of columns each, or ``bars``."""
    if "series" in chart:
        lines = [
            _line(chart["kind"], name, days)
            for name, days in chart["series"]
            if any(_counts(chart["kind"], number) for number in days)
        ]
        return {"title": chart["title"], "lines": lines[:SHOWN]}
    rows = [(label, number) for label, number in chart["rows"] if number]
    top = max((number for _, number in rows), default=0)
    bars = [
        {"label": label, "number": number, "width": max(1, round(100 * number / top))}
        for label, number in rows[:SHOWN]
    ]
    return {"title": chart["title"], "bars": bars, "more": max(0, len(rows) - SHOWN)}


def _counts(kind, number):
    """Whether a day's number is one to show: none of something is nothing, but a
    day on which 0% was on time is worth a mark."""
    return number is not None and (number > 0 or kind in FULL_COLUMN)


def _line(kind, name, days):
    known = [number for number in days if number is not None]
    top = FULL_COLUMN.get(kind) or max(known)
    heights = [
        max(1, round(TALLEST * number / top)) if _counts(kind, number) else 0 for number in days
    ]
    return {"name": name, "says": IN_ONE_NUMBER.get(kind, sum)(known), "heights": heights}


def _with_days(data):
    """The stored lists with their days as real ones."""
    out = dict(data)
    for part in ("solved", "open"):
        if part in data:
            rows = [{**row, "day": date.fromisoformat(row["day"])} for row in data[part]["rows"]]
            out[part] = {**data[part], "rows": rows}
    return out


def render(report, month, data, made_at, request=None):
    """The report as one page that needs nothing else. Printing it makes the PDF.
    With a *request* it is a page with a print button, without one an email."""
    context = {
        "report": report,
        "month": date_format(month, "F Y"),
        "first": month,
        "last": last_day(month),
        "data": _with_days(data),
        "charts": [drawing(chart) for chart in data.get("charts", [])],
        "made_at": made_at,
        "sender": CrmSettings.get_solo(),
        # A whole address: an email is read elsewhere.
        "logo": mailed_url(Organization.default(), "quotes:logo"),
        "on_screen": request is not None,
    }
    return render_to_string("crm/client_reports/page.html", context, request=request)


# -- sending -----------------------------------------------------------------


def of_other_clients(addresses, organization):
    """Which of *addresses* are of people at another client. They must not get this one.
    Somebody with a working account at this client keeps getting it, whoever else gives
    the same address."""
    people = User.objects.filter(role="customer").annotate(address=Lower("email"))
    people = people.filter(address__in=[address.lower() for address in addresses])
    ours = people.filter(organization=organization, is_active=True).values_list(
        "address", flat=True
    )
    others = people.exclude(organization=organization).values_list("address", flat=True)
    return sorted(set(others) - set(ours))


def send(report, month):
    """Email *month* of the report to each of its people, from the consultancy's inbox.
    Returns what went wrong, or "". What was stored is sent again as it was."""
    inbox = Inbox.get_default(Organization.default())
    if inbox is None:
        return _problem(report, "Not sent: there is no active inbox to send it from.")
    people = [address for address in report.recipients if not is_own_inbox(address)]
    if not people:
        return _problem(report, "Not sent: it has nobody to go to.")
    # They may have moved to another client since the addresses were written down. The
    # rest still get theirs: anybody can claim an address, and must not stop a report.
    others = of_other_clients(people, report.organization)
    people = [address for address in people if address.lower() not in others]
    left_out = (
        f"Left out, as they are at another client now: {', '.join(others)}." if others else ""
    )
    if not people:
        return _problem(report, f"Not sent. {left_out}")
    with transaction.atomic():
        # Two at once would both send it.
        ClientReport.objects.select_for_update().get(pk=report.pk)
        issue = ClientReportIssue.objects.filter(report=report, month=month).first()
        if issue is None:
            issue = ClientReportIssue.objects.create(
                report=report, month=month, data=gather(report, month)
            )
        page = render(report, month, issue.data, issue.made_at)
        subject = f"{report.name}: {date_format(month, 'F Y')}"
        words = "Your monthly report is in this email. Open it in a program that shows HTML."
        # One each, so that nobody sees the others' addresses.
        issue.emails.set(
            [
                email
                for address in people
                if (email := queue_mail(inbox, address, subject, words, html_body=page))
            ]
        )
        issue.sent_at = timezone.now()
        issue.save(update_fields=["sent_at"])
    _problem(report, left_out)
    return ""


def _problem(report, words):
    """Keep *words* for the report's page, as much of them as fits."""
    words = Truncator(words).chars(ClientReport._meta.get_field("problem").max_length)
    ClientReport.objects.filter(pk=report.pk).exclude(problem=words).update(problem=words)
    return words


def send_due(now=None):
    """Send every report whose day it is. Returns how many went out."""
    if not licensing.has_feature("crm"):
        return 0
    now = timezone.localtime(now)
    month = month_before(now.date())
    sent = 0
    for report in ClientReport.objects.filter(enabled=True).select_related("organization"):
        due = due_at(report, now.date())
        if now < due or report.active_since > due:
            continue
        if report.issues.filter(month=month).exclude(sent_at=None).exists():
            continue
        try:
            sent += not send(report, month)
        except Exception:
            # The others still have to go out.
            logger.exception("client report %s could not be sent", report.pk)
    return sent
