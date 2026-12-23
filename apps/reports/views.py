"""The two reports pages: the list of reports you can see, and one report."""

import calendar

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.reports.compute import visible_reports
from apps.reports.models import ReportSchedule
from apps.reports.schedule import (
    MAX_RECIPIENTS,
    next_run,
    refused_recipients,
    split_recipients,
)
from apps.reports.widgets import REPORT_WIDGETS
from apps.ui.live import render_live

STAFF_ROLES = ("agent", "admin")


@login_required
def reports_home(request):
    """The Reports page: every report the caller owns or that is shared."""
    if request.user.role not in STAFF_ROLES:
        return redirect("tickets:dashboard")
    search = request.GET.get("search", "").strip()
    reports = visible_reports(request.user, request.organization).select_related("owner")
    if search:
        reports = reports.filter(Q(name__icontains=search) | Q(description__icontains=search))
    ctx = {"reports": list(reports), "search": search}
    return render_live(request, "reports/list.html", "reports/_results.html", ctx)


@login_required
def report_page(request, report_id):
    """One report: a twelve-column grid with one card box per saved card."""
    if request.user.role not in STAFF_ROLES:
        return redirect("tickets:dashboard")
    report = visible_reports(request.user, request.organization).filter(id=report_id).first()
    if report is None:
        raise Http404("No such report.")

    cards = _cards(report)
    schedules = report.schedules.order_by("-active", "next_run_at")
    return render(
        request,
        "reports/report.html",
        {
            "report": report,
            "cards": cards,
            "schedules": schedules,
            "weekdays": list(calendar.day_name),
            "hours": range(24),
            "time_zone": settings.TIME_ZONE,
        },
    )


def _own_report(request, report_id):
    """The report, for its owner only; None sends anyone but staff away."""
    if request.user.role not in STAFF_ROLES:
        return None
    report = get_object_or_404(visible_reports(request.user, request.organization), id=report_id)
    if report.owner_id != request.user.pk:
        raise PermissionDenied("Only the owner can schedule this report.")
    return report


@login_required
@require_POST
def report_schedule_delete(request, report_id, schedule_id):
    report = _own_report(request, report_id)
    if report is None:
        return redirect("tickets:dashboard")
    get_object_or_404(report.schedules, id=schedule_id).delete()
    messages.success(request, "Scheduled email removed.")
    return redirect("reports:report_page", report_id=report.pk)


@login_required
@require_POST
def report_schedule(request, report_id):
    """Add a scheduled email to a report."""
    report = _own_report(request, report_id)
    if report is None:
        return redirect("tickets:dashboard")

    post = request.POST
    recipients = split_recipients(post.get("recipients", ""))
    bad = refused_recipients(post.get("recipients", ""))
    hour = _int_or_none(post.get("hour"))
    # "daily", or the number of a weekday.
    when = post.get("when", "")
    weekday = _int_or_none(when)
    weekly = when != ReportSchedule.Cadence.DAILY
    cadence = ReportSchedule.Cadence.WEEKLY if weekly else ReportSchedule.Cadence.DAILY

    errors = []
    if not recipients:
        errors.append("Add at least one recipient.")
    if bad:
        errors.append(f"Not an email address, or a customer's: {', '.join(bad)}.")
    if len(recipients) > MAX_RECIPIENTS:
        errors.append(f"A report goes to at most {MAX_RECIPIENTS} addresses.")
    if hour is None or not 0 <= hour <= 23:
        errors.append("The hour must be between 0 and 23.")
    if weekly and (weekday is None or not 0 <= weekday <= 6):
        errors.append("Choose every day, or a day of the week.")

    if errors:
        for error in errors:
            messages.error(request, error)
        return redirect("reports:report_page", report_id=report.pk)

    schedule = ReportSchedule(
        report=report,
        recipients=", ".join(recipients),
        cadence=cadence,
        weekday=weekday if weekly else None,
        hour=hour,
        active=True,
        created_by=request.user,
    )
    schedule.next_run_at = next_run(schedule, timezone.now())
    schedule.save()
    messages.success(request, "Scheduled emails for this report.")
    return redirect("reports:report_page", report_id=report.pk)


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _cards(report):
    """The saved cards that still name a known kind, each with its CSV link.

    The index is the card's position in ``report.widgets``, so a retired kind
    leaves a hole rather than shifting every later card onto the wrong data.
    """
    cards = []
    for position, card in enumerate(report.widgets):
        entry = REPORT_WIDGETS.get(card.get("kind"))
        if entry is None:
            continue
        size = entry["size"]
        cards.append(
            {
                "index": position,
                "title": card.get("title") or entry["title"],
                "how": entry["how"],
                "w": _grid(card, "w", size["w"]),
                "h": _grid(card, "h", size["h"]),
                "csv_url": reverse("reports:report_data_csv", args=[report.pk, position]),
            }
        )
    return cards


def _grid(card, key, fallback):
    value = card.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return fallback
    return value
