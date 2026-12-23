from django.db import IntegrityError, transaction
from django.db.models import Q
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response

from apps.licensing.gates import crm_figures_for

from .contract import WIDGET_SCHEMA_VERSION
from .data import widget_data
from .models import Dashboard, DashboardWidget, starter_dashboard
from .permissions import IsStaffRole
from .widgets import GRID_COLUMNS, GRID_MAX_ROWS, UNIVERSAL_SETTINGS, WIDGET_REGISTRY


def _serialize(dashboard, request_user):
    """A dashboard plus its widgets, in the shape the API returns."""
    return {
        "id": str(dashboard.id),
        "name": dashboard.name,
        "is_default": dashboard.is_default,
        "shared": dashboard.shared,
        "owner": dashboard.owner.username,
        "is_mine": dashboard.owner_id == request_user.id,
        "widgets": [
            {
                "id": str(w.id),
                "kind": w.kind,
                "x": w.x,
                "y": w.y,
                "w": w.w,
                "h": w.h,
                "settings": w.settings,
            }
            for w in dashboard.widgets.all()
        ],
    }


def _dashboards(request):
    return Dashboard.objects.for_org(request.organization)


def _visible_dashboards(request):
    """The caller's own dashboards, plus anything shared by a colleague."""
    own = _dashboards(request).filter(owner=request.user)
    if not own.exists():
        starter_dashboard(request.user, request.organization)
    shared = _dashboards(request).exclude(owner=request.user).filter(shared=True)
    return list(own.all()) + list(shared)


@api_view(["GET", "POST"])
@permission_classes([IsStaffRole])
def dashboard_list(request):
    """The caller's dashboards, plus any shared ones.

    A user with none is created a starter dashboard first, so the list is
    never empty.
    """
    if request.method == "GET":
        return Response([_serialize(d, request.user) for d in _visible_dashboards(request)])

    name = (request.data.get("name") or "").strip()
    if not name:
        return Response({"error": "name is required"}, status=status.HTTP_400_BAD_REQUEST)
    if len(name) > 120:
        return Response({"error": "name is too long (max 120)"}, status=status.HTTP_400_BAD_REQUEST)
    if _dashboards(request).filter(owner=request.user, name=name).exists():
        return Response(
            {"error": f"You already have a dashboard named {name!r}"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        board = Dashboard.objects.create(
            owner=request.user,
            organization=request.organization,
            name=name,
            is_default=not _dashboards(request).filter(owner=request.user).exists(),
        )
    except IntegrityError:
        # The exists() check above is not a lock. A double-clicked Create wins
        # it twice and the second insert still meets the constraint.
        return Response(
            {"error": f"You already have a dashboard named {name!r}"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return Response(_serialize(board, request.user), status=status.HTTP_201_CREATED)


@api_view(["GET", "PATCH", "DELETE"])
@permission_classes([IsStaffRole])
def dashboard_detail(request, dashboard_id):
    """One dashboard with its widgets.

    A dashboard is visible to its owner, or to anyone when ``shared`` is true.
    Editing is owner-only — a 404 for a stranger's dashboard, a 403 when a
    non-owner writes to a shared one.
    """
    board = _dashboards(request).filter(id=dashboard_id).first()
    if board is None:
        return Response({"error": "not found"}, status=status.HTTP_404_NOT_FOUND)
    if board.owner_id != request.user.id and not board.shared:
        return Response({"error": "not found"}, status=status.HTTP_404_NOT_FOUND)

    if request.method == "GET":
        return Response(_serialize(board, request.user))

    if board.owner_id != request.user.id:
        return Response(
            {"error": "only the owner may edit this dashboard"},
            status=status.HTTP_403_FORBIDDEN,
        )

    if request.method == "PATCH":
        data = request.data
        name = data.get("name")
        if name is not None:
            name = str(name).strip()
            if not name:
                return Response(
                    {"error": "name must not be empty"}, status=status.HTTP_400_BAD_REQUEST
                )
            if len(name) > 120:
                return Response(
                    {"error": "name is too long (max 120)"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            clash = (
                _dashboards(request)
                .filter(owner=request.user, name=name)
                .exclude(pk=board.pk)
                .exists()
            )
            if clash:
                return Response(
                    {"error": f"You already have a dashboard named {name!r}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            board.name = name
        if "is_default" in data:
            board.is_default = bool(data["is_default"])
        board.save()
        board.refresh_from_db()
        return Response(_serialize(board, request.user))

    # DELETE
    board.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


def _layout_widget_spec(kind):
    """The smallest size a widget of this kind may have, or None for an unknown kind."""
    from apps.vigil.widgets import is_remote

    if is_remote(kind):
        # A saved Vigil tile must survive an outage: accepted by name
        # alone, since its registry entry only exists while Vigil is
        # readable.
        return {"min_w": 2, "min_h": 2}
    return WIDGET_REGISTRY.get(kind)


def _whole_numbers(entry, first, second, default=None):
    """Two of a widget's numbers. ValueError, with a message to show, if either is not one."""
    try:
        return int(entry.get(first, default)), int(entry.get(second, default))
    except (TypeError, ValueError):
        raise ValueError(f"{first} and {second} must be integers") from None


def _plan_layout_widget(entry):
    """Check one posted widget and return the row to save.

    Raises ValueError with the message for the client when it cannot be placed.
    """
    if not isinstance(entry, dict):
        raise ValueError("each widget must be an object")
    kind = entry.get("kind")
    spec = _layout_widget_spec(kind)
    if spec is None:
        raise ValueError(f"unknown widget kind: {kind!r}")
    x, y = _whole_numbers(entry, "x", "y", default=0)
    if x < 0 or y < 0:
        raise ValueError("x and y must be non-negative")
    # Absent geometry is refused rather than defaulted. It used to fall
    # back to the registry's *default* size, which is larger than the
    # minimum — so a client that omitted w (Gridstack's save() drops it
    # when the width equals the widget's minimum) silently had every
    # minimum-sized widget grown to catalogue size on save, and the grid
    # reflowed around it. The server cannot know the intended size, so the
    # honest answer is to say the request is incomplete.
    if entry.get("w") is None or entry.get("h") is None:
        raise ValueError("each widget must carry w and h; a widget with no size cannot be placed")
    w, h = _whole_numbers(entry, "w", "h")
    w = max(spec["min_w"], min(w, GRID_COLUMNS))
    h = max(spec["min_h"], min(h, GRID_MAX_ROWS))
    return (entry.get("id"), kind, x, y, w, h, entry.get("settings"))


def _save_layout(board, planned):
    """Make the board hold exactly the planned widgets."""
    # Update in place rather than delete-and-recreate. Every save used to mint
    # a new UUID for every widget on the board, so any state keyed by widget id
    # was invalidated on each save — including the client's own lookup of kind
    # and settings, whose miss dropped the widget from the next payload.
    #
    # Widgets the client did not send are gone, and only those are deleted.
    with transaction.atomic():
        existing = {str(w.id): w for w in board.widgets.all()}
        kept: set[str] = set()

        for widget_id, kind, x, y, w, h, settings in planned:
            current = existing.get(str(widget_id)) if widget_id else None
            if current is not None:
                current.kind = kind
                current.x, current.y, current.w, current.h = x, y, w, h
                current.settings = settings
                current.save()
                kept.add(str(current.id))
            else:
                created = DashboardWidget.objects.create(
                    dashboard=board, kind=kind, x=x, y=y, w=w, h=h, settings=settings
                )
                kept.add(str(created.id))

        board.widgets.exclude(id__in=kept).delete()


@api_view(["PUT"])
@permission_classes([IsStaffRole])
def layout_update(request, dashboard_id):
    """Replace every widget on a dashboard in one transaction.

    Takes ``{"widgets": [{"kind", "x", "y", "w", "h", "settings"}, …]}``.
    An unknown ``kind`` is a 400 naming it; ``w``/``h`` are clamped to the
    registry's minimums and to the grid width.
    """
    board = _dashboards(request).filter(id=dashboard_id).first()
    if board is None or (board.owner_id != request.user.id and not board.shared):
        return Response({"error": "not found"}, status=status.HTTP_404_NOT_FOUND)
    if board.owner_id != request.user.id:
        return Response(
            {"error": "only the owner may edit this dashboard"},
            status=status.HTTP_403_FORBIDDEN,
        )

    widgets = request.data.get("widgets")
    if not isinstance(widgets, list):
        return Response({"error": "widgets must be a list"}, status=status.HTTP_400_BAD_REQUEST)

    try:
        planned = [_plan_layout_widget(entry) for entry in widgets]
    except ValueError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

    _save_layout(board, planned)
    board.refresh_from_db()
    return Response(_serialize(board, request.user))


@api_view(["POST"])
@permission_classes([IsStaffRole])
def dashboard_share(request, dashboard_id):
    """Share a dashboard with all staff of its organization, or stop sharing it.

    Body: ``{"shared": true}`` or ``{"shared": false}``.

    Sharing is read-only for everyone but the owner — the existing ownership
    rules in dashboard_detail and layout_update already enforce that, and this
    endpoint deliberately does not relax them.
    """
    board = _dashboards(request).filter(id=dashboard_id).first()
    if board is None or (board.owner_id != request.user.id and not board.shared):
        return Response({"error": "not found"}, status=status.HTTP_404_NOT_FOUND)
    if board.owner_id != request.user.id:
        return Response(
            {"error": "only the owner may share this dashboard"},
            status=status.HTTP_403_FORBIDDEN,
        )

    board.shared = bool(request.data.get("shared"))
    board.save(update_fields=["shared"])
    return Response(_serialize(board, request.user))


@api_view(["GET"])
@permission_classes([IsStaffRole])
def widget_data_view(request, kind):
    """One widget's data, in the shape its registry entry declares.

    Settings come from the query string and go through clean_settings, so an
    unknown key is ignored and an out-of-range number is clamped.
    """
    from apps.vigil.widgets import is_remote, remote_widget_data

    if is_remote(kind):
        raw = {key: request.query_params.get(key) for key in request.query_params}
        return Response(remote_widget_data(kind, raw, request.user))
    if kind not in WIDGET_REGISTRY:
        return Response(
            {"error": f"unknown widget kind: {kind!r}"}, status=status.HTTP_404_NOT_FOUND
        )
    raw = {key: request.query_params.get(key) for key in request.query_params}
    return Response(widget_data(kind, raw, request.user, request.organization))


@api_view(["GET"])
@permission_classes([IsStaffRole])
def catalog(request):
    """The widget registry, plus the grid width layouts are expressed against."""
    from .widgets import settings_for

    widgets = {
        kind: {**spec, "settings": settings_for(kind)}
        for kind, spec in WIDGET_REGISTRY.items()
        if spec.get("needs") != "crm" or crm_figures_for(request.user, request.organization)
    }
    from apps.vigil.widgets import remote_catalog

    for kind, entry in remote_catalog().items():
        widgets[kind] = {
            **entry,
            "settings": {**UNIVERSAL_SETTINGS, **entry["settings"]},
        }
    return Response(
        {
            "widgets": widgets,
            "grid_columns": GRID_COLUMNS,
            "schema_version": WIDGET_SCHEMA_VERSION,
        }
    )


@api_view(["GET"])
@permission_classes([IsStaffRole])
def saved_view_options(request):
    """Every saved view a ``saved_view`` setting may name, as ``[[id, name], …]``.

    First entry is always the 0 pseudo-view — "All open tickets", which is
    what a ticket-list widget shows with no view chosen. A view is offered
    when the caller owns it or someone shared it; anything else does not
    exist as far as this endpoint is concerned, so the picker cannot leak the
    names of other people's private filters.
    """
    from apps.tickets.models import SavedView

    own = SavedView.objects.for_org(request.organization)
    views = own.filter(Q(owner=request.user) | Q(is_shared=True)).order_by("name")
    return Response([[0, "All open tickets"]] + [[v.pk, v.name] for v in views])


@api_view(["GET"])
@permission_classes([IsStaffRole])
def project_options(request):
    """Every project a ``project`` setting may name, as ``[[key, "KEY — Name"], …]``.

    First entry is always the "" pseudo-choice — "Pick a project" — which is
    what a project widget shows with nothing chosen yet. Archived projects
    are not offered: their widgets would only ever show a stale figure.
    """
    from apps.projects.models import Project

    own = Project.objects.for_org(request.organization)
    projects = own.filter(is_archived=False).order_by("key")
    return Response([["", "Pick a project"]] + [[p.key, f"{p.key} — {p.name}"] for p in projects])


@api_view(["GET"])
@permission_classes([IsStaffRole])
def report_card_options(request):
    """Every card a ``report_card`` setting may name, as ``[[id, "Report — Card"], …]``.

    First entry is always the "" pseudo-choice — "Pick a report card". A card
    is addressed as ``"<report uuid>:<index>"``, which is what the widget's
    setting stores; a report the caller cannot see does not exist here, so the
    picker cannot leak the names of other people's private reports.
    """
    from apps.reports.compute import visible_reports
    from apps.reports.widgets import REPORT_WIDGETS

    options = []
    for report in visible_reports(request.user, request.organization).order_by("name"):
        for i, card in enumerate(report.widgets):
            title = card.get("title") or REPORT_WIDGETS[card["kind"]]["title"]
            options.append([f"{report.id}:{i}", f"{report.name} — {title}"])
    return Response([["", "Pick a report card"]] + options)
