import csv
import math
from datetime import date
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.licensing.gates import business_page
from apps.reports.csvsafe import safe_row
from apps.tickets.models import Ticket
from apps.tickets.permissions import can_manage_ticket
from config.features import feature_enabled

from . import permissions, reports
from .forms import TimeEntryForm
from .models import TimeEntry

CSV_COLUMNS = [
    "entry_date",
    "ticket_id",
    "ticket_title",
    "user",
    "department",
    "minutes",
    "billable",
    "hourly_rate",
    "amount",
    "note",
]


def _require_feature():
    # URLs are gated at import time too; this covers the app being installed
    # while the feature is reported off (and makes the 404 testable).
    if not feature_enabled("timetracking"):
        raise Http404


@login_required
@require_POST
def ticket_time_add(request, ticket_pk):
    _require_feature()
    ticket = get_object_or_404(Ticket.objects.for_org(request.organization), pk=ticket_pk)
    if not permissions.can_log_time(request.user, ticket):
        raise PermissionDenied
    form = TimeEntryForm(request.POST)
    if not form.is_valid():
        for field_errors in form.errors.values():
            for error in field_errors:
                messages.error(request, error)
        return redirect("tickets:ticket_detail", pk=ticket.pk)
    entry = form.save(commit=False)
    entry.ticket = ticket
    entry.user = request.user
    entry.save()
    messages.success(request, "Time logged.")
    return redirect("tickets:ticket_detail", pk=ticket.pk)


@login_required
@require_POST
def ticket_time_delete(request, entry_pk):
    _require_feature()
    entry = get_object_or_404(TimeEntry, pk=entry_pk, ticket__organization=request.organization)
    if not permissions.can_edit_entry(request.user, entry):
        raise PermissionDenied
    ticket_pk = entry.ticket_id
    if hasattr(entry, "crm_billed"):
        messages.error(request, "This time is on an invoice or a contract already.")
    else:
        entry.delete()  # hard delete in this phase
        messages.success(request, "Time entry deleted.")
    return redirect("tickets:ticket_detail", pk=ticket_pk)


def _running_entry(user):
    return (
        TimeEntry.objects.filter(user=user, started_at__isnull=False, ended_at__isnull=True)
        .select_related("ticket")
        .first()
    )


@login_required
@require_POST
def timer_start(request, ticket_pk):
    _require_feature()
    ticket = get_object_or_404(Ticket.objects.for_org(request.organization), pk=ticket_pk)
    if not permissions.can_log_time(request.user, ticket):
        raise PermissionDenied
    refusal = "You already have a timer running. Stop it before starting another."
    if _running_entry(request.user) is not None:
        messages.error(request, refusal)
        return redirect("tickets:ticket_detail", pk=ticket.pk)
    now = timezone.now()
    try:
        # The partial unique constraint is the real guard against two starts
        # racing past the check above; a lost race is a refusal, not a 500.
        with transaction.atomic():
            TimeEntry.objects.create(
                ticket=ticket,
                user=request.user,
                entry_date=timezone.localdate(now),
                minutes=0,
                started_at=now,
            )
    except IntegrityError:
        messages.error(request, refusal)
        return redirect("tickets:ticket_detail", pk=ticket.pk)
    messages.success(request, "Timer started.")
    return redirect("tickets:ticket_detail", pk=ticket.pk)


@login_required
@require_POST
def timer_stop(request, entry_pk):
    _require_feature()
    # One's own timer can be stopped from any organization; others' only in one's own.
    reachable = Q(user=request.user) | Q(ticket__organization__in=request.organizations)
    entry = get_object_or_404(
        TimeEntry.objects.select_related("ticket").filter(reachable), pk=entry_pk
    )
    if not permissions.can_run_timer(request.user, entry):
        raise PermissionDenied
    ticket_pk = entry.ticket_id
    if entry.started_at is None or entry.ended_at is not None:
        messages.error(request, "That timer is not running.")
        return redirect("tickets:ticket_detail", pk=ticket_pk)
    now = timezone.now()
    elapsed_seconds = (now - entry.started_at).total_seconds()
    entry.ended_at = now
    entry.minutes = max(1, math.ceil(elapsed_seconds / 60))
    entry.save(update_fields=["ended_at", "minutes"])
    messages.success(request, "Timer stopped. Time logged.")
    if entry.ticket.organization_id != request.organization.pk:
        # Started before switching organization: that ticket is a 404 from here.
        return redirect("tickets:ticket_list")
    return redirect("tickets:ticket_detail", pk=ticket_pk)


def _require_staff(request):
    if not can_manage_ticket(request.user):
        raise PermissionDenied


def _parse_date(value):
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _report_range(request):
    """Start and end from the query string; the current month by default."""
    today = timezone.localdate()
    start = _parse_date(request.GET.get("start")) or today.replace(day=1)
    end = _parse_date(request.GET.get("end")) or today
    if start > end:
        start = end
    return start, end


@login_required
def report(request):
    """Staff billing totals over a date range, grouped one way at a time."""
    _require_feature()
    _require_staff(request)
    start, end = _report_range(request)
    group_by = request.GET.get("group", "agent")
    if group_by not in reports.GROUPINGS:
        group_by = "agent"
    rows = reports.totals(start, end, group_by, request.organizations)
    return render(
        request,
        "timetracking/report.html",
        {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "group_by": group_by,
            "groupings": reports.GROUPINGS,
            "rows": rows,
            "total_minutes": sum(row["minutes"] for row in rows),
            "total_amount": sum((row["amount"] for row in rows), Decimal("0.00")),
        },
    )


@login_required
def report_csv(request):
    """Every entry in the range as CSV; a SQSY Business feature (#47)."""
    _require_feature()
    _require_staff(request)
    gated = business_page(request, "csv_export", what="CSV export")
    if gated is not None:
        return gated
    start, end = _report_range(request)
    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="jackil-time.csv"'
    writer = csv.writer(response)
    writer.writerow(CSV_COLUMNS)
    for entry in reports.entries_between(start, end, request.organizations):
        department = entry.ticket.department
        writer.writerow(
            safe_row(
                [
                    entry.entry_date.isoformat(),
                    entry.ticket_id,
                    entry.ticket.title,
                    entry.user.username,
                    department.name if department else "",
                    entry.minutes,
                    str(entry.billable).lower(),
                    entry.hourly_rate,
                    entry.amount,
                    entry.note,
                ]
            )
        )
    return response


def ticket_time_context(user, ticket):
    """What the Time card on the ticket page needs; empty for customers."""
    if not permissions.can_log_time(user, ticket):
        return {}
    entries = list(ticket.time_entries.select_related("user").order_by("-entry_date", "-pk"))
    for entry in entries:
        entry.can_delete = permissions.can_edit_entry(user, entry)
    return {
        "can_log_time": True,
        "time_entries": entries,
        "time_total_minutes": sum(entry.minutes for entry in entries),
        "time_billable_minutes": sum(entry.minutes for entry in entries if entry.billable),
        # Most time is logged the day it is worked.
        "time_form": TimeEntryForm(initial={"entry_date": timezone.localdate()}),
        "running_timer": _running_entry(user),
    }
