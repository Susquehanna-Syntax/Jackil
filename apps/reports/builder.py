"""The report builder: what a report covers, its charts, and who sees it."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404
from django.shortcuts import redirect, render

from apps.accounts.models import Department
from apps.projects.models import Project
from apps.reports.access import may_use
from apps.reports.api import DEFAULT_CARDS
from apps.reports.compute import validate_report, visible_reports
from apps.reports.models import Report
from apps.reports.widgets import GROUPS, REPORT_WIDGETS
from apps.tickets.models import SavedView

STAFF_ROLES = ("agent", "admin")
CHART_WORDS = {"line": "Line", "bar": "Bars", "stacked-bar": "Stacked bars", "table": "Table"}
#: How wide a card is, of the twelve columns of the page.
WIDTHS = [(4, "A third"), (6, "Half"), (8, "Two thirds"), (12, "All of it")]


@login_required
def report_create(request):
    """A new report. Nothing is kept until it is saved."""
    if request.user.role not in STAFF_ROLES:
        return redirect("tickets:dashboard")
    report = Report(owner=request.user, organization=request.organization, widgets=DEFAULT_CARDS)
    return _edit(request, report)


@login_required
def report_edit(request, report_id):
    """Everything about one report, in a few steps. Only its owner may change it."""
    if request.user.role not in STAFF_ROLES:
        return redirect("tickets:dashboard")
    report = visible_reports(request.user, request.organization).filter(id=report_id).first()
    if report is None:
        raise Http404("No such report.")
    if report.owner_id != request.user.pk:
        raise PermissionDenied("Only the owner can change this report.")
    if request.POST.get("action") == "delete":
        report.delete()
        messages.success(request, "Report deleted.")
        return redirect("reports:reports_home")
    return _edit(request, report)


def _edit(request, report):
    if request.method != "POST":
        return _render(request, report, _saved(report), [])
    values = _posted(request.POST)
    errors = validate_report(values, request.user, request.organization)
    if errors:
        return _render(request, report, values, errors)
    _save(report, values)
    messages.success(request, "Report saved.")
    return redirect("reports:report_page", report_id=report.pk)


def _save(report, values):
    report.name = values["name"].strip()
    report.description = values["description"]
    report.shared = values["shared"]
    report.range_days = int(values["range_days"])
    report.widgets = values["widgets"]
    report.save()
    for key in ("departments", "projects", "saved_views"):
        getattr(report, key).set(values[key])


def _saved(report):
    """The report as it stands, in the shape the form posts."""
    values = {
        "name": report.name,
        "description": report.description,
        "shared": report.shared,
        "range_days": report.range_days,
        "widgets": [dict(card) for card in report.widgets if isinstance(card, dict)],
    }
    for key in ("departments", "projects", "saved_views"):
        new = report._state.adding
        values[key] = [] if new else list(getattr(report, key).values_list("pk", flat=True))
    return values


def _posted(post):
    return {
        "name": post.get("name", ""),
        "description": post.get("description", ""),
        "shared": post.get("shared") == "on",
        "range_days": post.get("range_days"),
        "departments": _ids(post, "departments"),
        "projects": _ids(post, "projects"),
        "saved_views": _ids(post, "saved_views"),
        "widgets": _cards(post),
    }


def _cards(post):
    """The posted cards by their order field. A number without a kind is one that
    was removed on the page."""
    # Far more than a report holds, so that too many are refused and not cut off.
    count = min(_int_or_none(post.get("card_count")) or 0, 1000)
    cards = []
    for i in range(count):
        if f"card-{i}-kind" in post:
            order = _int_or_none(post.get(f"card-{i}-order"))
            cards.append((i if order is None else order, _card(post, i)))
    # Python's sort leaves ties as they were: in the order they were posted.
    return [card for _, card in sorted(cards, key=lambda pair: pair[0])]


def _card(post, i):
    """One posted card row as a saved card dict."""
    kind = post.get(f"card-{i}-kind", "")
    entry = REPORT_WIDGETS.get(kind)
    card = {"kind": kind}

    # A select always posts one of its own values, so the kind's default chart
    # cannot be told apart from a pick of it; saving it is how the rest of the
    # app spells "the default chart" (the API writes it into new cards too).
    chart = post.get(f"card-{i}-chart", "").strip()
    if entry is not None and (not chart or chart not in entry["charts"]):
        chart = entry["chart"]
    if chart:
        card["chart"] = chart

    for field in ("title", "x_label", "y_label"):
        value = post.get(f"card-{i}-{field}", "").strip()
        if value:
            card[field] = value

    for size in ("w", "h"):
        number = _int_or_none(post.get(f"card-{i}-{size}"))
        if number is not None:
            card[size] = number
    return card


def _ids(post, key):
    return [pk for pk in (_int_or_none(v) for v in post.getlist(key)) if pk is not None]


def _source_rows(queryset, name_of, chosen):
    """One of the three source lists, with the report's own ticks marked."""
    return [{"id": obj.pk, "name": name_of(obj), "checked": obj.pk in chosen} for obj in queryset]


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _render(request, report, values, errors):
    """The editor, showing *values* — the saved ones on GET, the posted ones back."""
    user = request.user

    def own(model):
        return model.objects.for_org(request.organization)

    kinds = _kinds(request)
    cards = [
        _row(index, card)
        for index, card in enumerate(values["widgets"])
        if card.get("kind") in REPORT_WIDGETS
    ]
    return render(
        request,
        "reports/edit.html",
        {
            "report": report,
            "is_new": report._state.adding,
            "errors": errors,
            "cards": cards,
            # What a card just added looks like; the page puts its number in.
            "blanks": [_row("NEW", {"kind": kind}) for kind in kinds],
            "kinds": [
                {"id": kind, "name": entry["title"], "note": entry["description"]}
                for kind, entry in kinds.items()
            ],
            "ranges": Report.RANGES,
            "name": values["name"],
            "description": values["description"],
            "shared": values["shared"],
            "range_days": values["range_days"],
            "departments": _source_rows(
                own(Department).order_by("name"), lambda row: row.name, values["departments"]
            ),
            "projects": _source_rows(
                own(Project).filter(is_archived=False).order_by("key"),
                lambda row: f"{row.key} — {row.name}",
                values["projects"],
            ),
            "saved_views": _source_rows(
                own(SavedView).filter(Q(owner=user) | Q(is_shared=True)).order_by("name"),
                lambda row: row.name,
                values["saved_views"],
            ),
        },
    )


def _row(index, card):
    """One card as the page shows it."""
    entry = REPORT_WIDGETS[card["kind"]]
    width = card.get("w", entry["size"]["w"])
    return {
        "index": index,
        "kind": card["kind"],
        "name": entry["title"],
        "how": entry["how"],
        "chart": card.get("chart") or entry["chart"],
        "charts": [(chart, CHART_WORDS[chart]) for chart in entry["charts"]],
        "title": card.get("title", ""),
        "x_label": card.get("x_label", ""),
        "y_label": card.get("y_label", ""),
        "x_words": entry["x_label"],
        "y_words": entry["y_label"],
        "w": width,
        # One of another width, from the API, keeps it.
        "widths": WIDTHS if width in dict(WIDTHS) else [*WIDTHS, (width, f"{width} of 12 columns")],
        "h": card.get("h", entry["size"]["h"]),
    }


def _kinds(request):
    """The kinds of card this person may add, group by group."""
    return {
        kind: entry
        for group in GROUPS
        for kind, entry in REPORT_WIDGETS.items()
        if entry["group"] == group and may_use(entry, request.user, request.organization)
    }
