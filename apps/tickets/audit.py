"""The audit log: what changed on tickets and issues, in one list (issue #14)."""

import csv
import io
from datetime import datetime, time, timedelta
from heapq import merge

from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import StreamingHttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date

from apps.licensing.gates import business_page

from . import permissions
from .models import TicketEvent

PAGE_SIZE = 100
# Each page reads all the newer ones too; the CSV holds everything.
MAX_PAGE = 100
CSV_HEADER = ["Key", "Title", "Field", "Old", "New", "Actor", "Time"]


@login_required
def audit_log(request):
    """Every recorded change in the organization, newest first (staff only)."""
    if not permissions.is_staff(request.user):
        return redirect("tickets:dashboard")
    gated = business_page(request, "audit_log", what="Audit log")
    if gated is not None:
        return gated
    if request.GET.get("format") == "csv":
        return _csv(_rows(request))

    page = request.GET.get("page", "")
    page = int(page) if page.isdecimal() and len(page) < 6 else 1
    page = min(max(page, 1), MAX_PAGE)
    # One more than fits tells whether there is a next page.
    rows = list(_rows(request, limit=page * PAGE_SIZE + 1))[(page - 1) * PAGE_SIZE :]
    context = {
        "rows": rows[:PAGE_SIZE],
        "filters": {name: request.GET.get(name, "") for name in ("from", "to", "actor")},
        "csv_query": _query(request, format="csv"),
        "newer_query": _query(request, page=page - 1) if page > 1 else "",
        "older_query": _query(request, page=page + 1)
        if len(rows) > PAGE_SIZE and page < MAX_PAGE
        else "",
    }
    return render(request, "tickets/audit.html", context)


def _query(request, **changes):
    query = request.GET.copy()
    query.pop("page", None)
    for name, value in changes.items():
        query[name] = value
    return query.urlencode()


def _rows(request, limit=None):
    """The matching changes, at most *limit* from each table. Both tables are read newest first
    and merged on the way, so an export never holds the whole history."""
    from apps.projects.models import IssueEvent

    organization = request.organization
    tickets = TicketEvent.objects.filter(ticket__organization=organization)
    issues = IssueEvent.objects.filter(issue__project__organization=organization)
    issue_row = _issue_reader(organization)
    sources = [
        map(_ticket_row, _read(request, tickets.select_related("ticket", "actor"), limit)),
        map(issue_row, _read(request, issues.select_related("issue__project", "actor"), limit)),
    ]
    return merge(*sources, key=lambda row: row["time"], reverse=True)


def _read(request, events, limit):
    events = _filtered(events, request.GET).order_by("-created_at", "-pk")
    return events[:limit] if limit else events.iterator(chunk_size=1000)


def _filtered(events, params):
    first, last = _midnight(params.get("from")), _midnight(params.get("to"))
    if first:
        events = events.filter(created_at__gte=first)
    if last:
        events = events.filter(created_at__lt=last + timedelta(days=1))
    actor = params.get("actor", "").strip()
    if actor.lower() == "system":
        events = events.filter(actor=None)
    elif actor:
        events = events.filter(Q(actor__username__iexact=actor) | Q(actor__email__iexact=actor))
    return events


def _midnight(text):
    """The start of a day as the reader's clock has it, or None."""
    try:
        day = parse_date(text or "")
    except ValueError:  # 2026-02-31
        return None
    return timezone.make_aware(datetime.combine(day, time.min)) if day else None


def _row(event, thing, field, old, new):
    actor = event.actor
    return {
        "key": thing,
        "field": field,
        "old": old,
        "new": new,
        "actor": (actor.get_full_name() or actor.username) if actor else "System",
        "time": event.created_at,
    }


def _ticket_row(event):
    row = _row(event, event.ticket.display_key, event.field, event.old_value, event.new_value)
    return {**row, "title": event.ticket.title, "ticket": event.ticket}


def _issue_reader(organization):
    """What turns an issue event into a row. Its data holds the ids of columns,
    sprints and people, whose names are read once here."""
    from apps.accounts.models import User
    from apps.projects.models import Column, Sprint

    columns = dict(
        Column.objects.filter(project__organization=organization).values_list("pk", "name")
    )
    sprints = dict(
        Sprint.objects.filter(project__organization=organization).values_list("pk", "name")
    )
    people = {}

    def person(pk):
        if pk and pk not in people:
            user = User.objects.filter(pk=pk).first()
            people[pk] = (user.get_full_name() or user.username) if user else ""
        return people.get(pk, "")

    def shown(value):
        return "" if value is None else value

    def read(event):
        data = event.data or {}
        field, old, new = {
            "moved": ("column", columns.get(data.get("from")), columns.get(data.get("to"))),
            "sprint_added": ("sprint", "", sprints.get(data.get("sprint"))),
            "sprint_removed": ("sprint", sprints.get(data.get("sprint")), ""),
            "points": ("points", data.get("from"), data.get("to")),
            "assigned": ("assignee", "", person(data.get("assignee"))),
        }.get(event.kind, (event.kind, "", ""))
        issue = event.issue
        return {**_row(event, issue.key, field, shown(old), shown(new)), "title": issue.title}

    return read


def _csv(rows):
    from apps.reports.csvsafe import safe_row

    def line(values):
        out = io.StringIO()
        csv.writer(out).writerow(safe_row(values))
        return out.getvalue()

    def lines():
        yield line(CSV_HEADER)
        for row in rows:
            cells = [row[name] for name in ("key", "title", "field", "old", "new", "actor")]
            yield line([*cells, row["time"].isoformat()])

    response = StreamingHttpResponse(lines(), content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="jackil-audit.csv"'
    return response
