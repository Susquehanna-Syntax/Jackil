"""Pages for the reports a client gets by email every month."""

from datetime import date

from django.contrib import messages
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.formats import date_format
from django.views.decorators.http import require_POST

from . import client_reports as monthly
from .access import companies, company_or_404, contacts, crm_page
from .forms import ClientReportForm
from .models import ClientReport


def _reports(request):
    return ClientReport.objects.filter(organization__in=companies(request)).select_related(
        "organization"
    )


def _report_or_404(request, pk):
    return get_object_or_404(_reports(request), pk=pk)


@crm_page
def report_list(request):
    query = request.GET.get("q", "").strip()
    rows = _reports(request)
    if query:
        rows = rows.filter(name__icontains=query) | rows.filter(organization__name__icontains=query)
    rows = list(rows)
    for report in rows:
        report.next = monthly.next_due(report)
    return render(request, "crm/client_reports/list.html", {"reports": rows, "q": query})


@crm_page
def report_create(request):
    report = ClientReport(created_by=request.user, name="Your month with us")
    slug = request.GET.get("company", "")
    if slug:
        report.organization = company_or_404(request, slug)
    return _editor(request, report)


@crm_page
def report_edit(request, pk):
    return _editor(request, _report_or_404(request, pk))


def _editor(request, report):
    charts = monthly.usable_charts()
    form = ClientReportForm(
        request.POST or None, instance=report, companies=companies(request), charts=charts
    )
    if request.method == "POST" and form.is_valid():
        report = form.save()
        messages.success(request, f"“{report.name}” is saved.")
        return redirect("client_reports:detail", report.pk)
    context = {
        "form": form,
        "report": report,
        "is_new": report._state.adding,
        "chart_words": {kind: entry["description"] for kind, entry in charts.items()},
    }
    return render(request, "crm/client_reports/editor.html", context)


@crm_page
def report_detail(request, pk):
    report = _report_or_404(request, pk)
    issues = list(report.issues.prefetch_related("emails"))
    for issue in issues:
        emails = issue.emails.all()
        issue.not_sent = [email.to_addr for email in emails if email.status in ("failed", "dead")]
        issue.waiting = any(email.status == "queued" for email in emails)
        issue.people = [email.to_addr for email in emails]
    context = {
        "report": report,
        "issues": issues,
        "next": monthly.next_due(report),
        "last_month": monthly.month_before(timezone.localdate()),
        "parts": [words for part, words in ClientReport.PARTS.items() if part in report.parts],
        "charts": [
            entry["title"]
            for kind, entry in monthly.usable_charts().items()
            if kind in report.charts
        ],
    }
    return render(request, "crm/client_reports/detail.html", context)


@crm_page
def report_page(request, pk, year, month):
    """One month: as it was sent, or else as it would be sent now."""
    report = _report_or_404(request, pk)
    if not (1 <= month <= 12 and year >= 2000):
        raise Http404("No such month.")
    wanted = date(year, month, 1)
    if wanted > timezone.localdate():
        raise Http404("That month has not been.")
    issue = report.issues.filter(month=wanted).first()
    if issue:
        page = monthly.render(report, wanted, issue.data, issue.made_at, request)
    else:
        data = monthly.gather(report, wanted)
        page = monthly.render(report, wanted, data, timezone.now(), request)
    return HttpResponse(page)


@crm_page
@require_POST
def report_send(request, pk):
    """Send last month's now, also when it was sent before."""
    report = _report_or_404(request, pk)
    month = monthly.month_before(timezone.localdate())
    problem = monthly.send(report, month)
    if problem:
        messages.error(request, problem)
    else:
        messages.success(request, f"{date_format(month, 'F Y')} is on its way.")
    return redirect("client_reports:detail", pk)


@crm_page
@require_POST
def report_delete(request, pk):
    report = _report_or_404(request, pk)
    report.delete()
    messages.success(request, f"“{report.name}” is deleted. Nothing more is sent.")
    return redirect("client_reports:list")


@crm_page
def report_people(request):
    """The contacts of one company, for the picker beside the addresses."""
    wanted = request.GET.get("company", "")
    people = contacts(request).filter(is_active=True).exclude(email="")
    people = people.filter(organization=wanted) if wanted.isdecimal() else people.none()
    for word in request.GET.get("q", "").split():
        people = (
            people.filter(first_name__icontains=word)
            | people.filter(last_name__icontains=word)
            | people.filter(username__icontains=word)
            | people.filter(email__icontains=word)
        )
    fields = ("pk", "username", "first_name", "last_name", "email", "avatar_color", "department")
    return JsonResponse({"users": list(people.order_by("username").values(*fields)[:50])})
