from datetime import date, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from apps.links.models import DynamicLink
from apps.tickets.models import Ticket
from apps.ui.live import render_live
from apps.vigil import client as vigil_client
from apps.vigil.client import (
    DOWN_SECONDS,
    VigilRejected,
    VigilUnavailable,
    get_client,
    vigil_capabilities,
)
from apps.vigil.devices import can_write_devices, device_payload
from apps.vigil.errors import error_lines
from apps.vigil.hosts import host_for, suggest_host
from apps.vigil.links import DOWN_KEY

from .forms import ItemForm, ItemKindForm
from .models import Item, ItemKind
from .permissions import (
    can_delete_items,
    can_edit_items,
    can_manage_kinds,
    can_view_items,
)

#: Statuses that mean a linked ticket is no longer open.
CLOSED_TICKET_STATUSES = ["resolved", "closed"]

#: How far ahead the "Warranty ending" chip looks.
WARRANTY_WINDOW_DAYS = 90

#: The quick chips under the kind tabs, in display order.
CHIP_LABELS = [
    ("warranty", "Warranty ending"),
    ("mine", "Mine"),
    ("unowned", "No owner"),
    ("open_tickets", "Has open tickets"),
]

#: The Vigil-backed tabs on the Dynamic Items list, in display order.
VIGIL_TABS = {
    "vigil-host": {"label": "Hosts", "type": "host", "hint": "Type to find hosts in Vigil"},
    "vigil-device": {
        "label": "Devices",
        "type": "device",
        "hint": "Type to find devices in Vigil",
    },
}


#: Kind colours with no matching ``.t-*`` tab class of their own.
TAB_COLOURS = {"lavender": "lav", "coral": "rose"}


def _tab_colour(icon_color):
    return TAB_COLOURS.get(icon_color, icon_color)


def _vigil_tab(slug: str) -> dict | None:
    """The Hosts/Devices tab definition, or None when this Vigil lacks it."""
    if get_client() is None:
        return None
    # While Vigil is down the tab stays, showing it as unavailable, rather
    # than reading a failed capability ping as "this Vigil has no devices".
    if slug == "vigil-device" and "devices" not in vigil_capabilities() and not cache.get(DOWN_KEY):
        return None
    tab = VIGIL_TABS[slug]
    return {
        "label": tab["label"],
        "note": "from Vigil",
        "colour": "sky" if slug == "vigil-host" else "peach",
        "value": slug,
        "url": f"?kind={slug}",
    }


def _vigil_rows(slug: str, q: str):
    """Live Vigil rows for a Hosts or Devices tab: ``(rows, hint)``."""
    if _vigil_tab(slug) is None:
        return [], ""
    client = get_client()
    if client is None:
        return [], ""
    tab = VIGIL_TABS[slug]
    if len(q) < 2:
        return [], tab["hint"]
    if cache.get(DOWN_KEY):
        return [], "Vigil unavailable"
    try:
        found = client.search(q, type=tab["type"])
    except VigilUnavailable as exc:
        cache.set(DOWN_KEY, str(exc), DOWN_SECONDS)
        return [], "Vigil unavailable"
    rows = []
    for item in found:
        url = str(item.get("url") or "")
        rows.append(
            {
                "label": str(item.get("label") or item.get("id") or ""),
                "sub": str(item.get("sub") or ""),
                "status": str(item.get("status") or ""),
                "tone": str(item.get("tone") or ""),
                "url": url if url.startswith(("http://", "https://")) else "",
            }
        )
    return rows, ""


def _item_or_404(request, pk):
    items = Item.objects.for_org(request.organization)
    return get_object_or_404(items.select_related("kind", "owner", "department"), pk=pk)


def _open_ticket_item_ids(own_items):
    """Item pks with a link, in either direction, to a ticket still open.

    Two queries, one per direction; the join runs on the link table's own
    (type, id) index because a DynamicLink end is addressed by type and id
    rather than by a foreign key. The id sets are built separately so an Item
    pk can never be matched against a ticket number that happens to equal it.
    """
    item_pks = {str(pk) for pk in own_items.values_list("pk", flat=True)}
    as_source = DynamicLink.objects.filter(
        source_type="item",
        target_type="ticket",
        source_id__in=item_pks,
    ).values_list("source_id", "target_id")
    as_target = DynamicLink.objects.filter(
        source_type="ticket",
        target_type="item",
        target_id__in=item_pks,
    ).values_list("target_id", "source_id")

    open_tickets = set(
        Ticket.objects.exclude(status__in=CLOSED_TICKET_STATUSES).values_list("pk", flat=True)
    )
    ticket_ids = {str(pk) for pk in open_tickets}
    return {
        item_id
        for item_id, ticket_id in list(as_source) + list(as_target)
        if ticket_id in ticket_ids
    }


def _item_chips(request):
    """The filter buttons above the list, and which are on."""
    return [
        {"name": name, "label": label, "checked": bool(request.GET.get(name))}
        for name, label in CHIP_LABELS
    ]


def _apply_item_chips(request, items, chips, own_items):
    """Narrow the list by each filter button that is on."""
    checked = {chip["name"] for chip in chips if chip["checked"]}
    today = date.today()
    if "warranty" in checked:
        items = items.filter(
            warranty_end__gte=today,
            warranty_end__lte=today + timedelta(days=WARRANTY_WINDOW_DAYS),
        )
    if "mine" in checked:
        items = items.filter(owner=request.user)
    if "unowned" in checked:
        items = items.filter(owner__isnull=True)
    if "open_tickets" in checked:
        items = items.filter(pk__in=_open_ticket_item_ids(own_items))
    return items


def _filter_item_list(request, own_items, query, kind_slug, chips, vigil_kind):
    """The organization's items, after the search, the kind and the filter buttons."""
    items = own_items.select_related("kind", "owner", "department")
    if vigil_kind:
        return items
    if query:
        items = items.filter(
            Q(name__icontains=query) | Q(vendor__icontains=query) | Q(notes__icontains=query)
        )
    if kind_slug:
        items = items.filter(kind__slug=kind_slug)
    return _apply_item_chips(request, items, chips, own_items)


def _item_tabs(own_items, kinds, kind_slug, vigil_kind):
    """One tab for each kind, with its count."""
    counts = {kind.pk: kind.items.count() for kind in kinds}
    tabs = [
        {
            "label": "All",
            "colour": "all",
            "count": own_items.count(),
            "url": "?",
            "active": not kind_slug,
            "value": "",
        }
    ]
    for slug in VIGIL_TABS:
        tab = _vigil_tab(slug)
        if tab is not None:
            tab["active"] = vigil_kind == slug
            tabs.append(tab)
    tabs += [
        {
            "label": kind.name,
            "colour": _tab_colour(kind.icon_color),
            "count": counts[kind.pk],
            "url": f"?kind={kind.slug}",
            "active": kind.slug == kind_slug,
            "value": kind.slug,
        }
        for kind in kinds
    ]
    return tabs


@login_required
def item_list(request):
    if not can_view_items(request.user):
        raise PermissionDenied

    query = request.GET.get("q", "").strip()
    kind_slug = request.GET.get("kind", "").strip()
    vigil_kind = kind_slug if kind_slug in VIGIL_TABS else ""
    chips = _item_chips(request)

    vigil_rows, vigil_hint = ([], "")
    if vigil_kind:
        vigil_rows, vigil_hint = _vigil_rows(vigil_kind, query)

    own_items = Item.objects.for_org(request.organization)
    items = _filter_item_list(request, own_items, query, kind_slug, chips, vigil_kind)
    kinds = list(ItemKind.objects.for_org(request.organization))
    tabs = _item_tabs(own_items, kinds, kind_slug, vigil_kind)

    ctx = {
        "items": items,
        "kinds": kinds,
        "query": query,
        "kind_slug": kind_slug,
        "tabs": tabs,
        "chips": [] if vigil_kind else chips,
        "can_manage_kinds": can_manage_kinds(request.user),
        "vigil_rows": vigil_rows,
        "vigil_hint": vigil_hint,
        "vigil_kind": vigil_kind,
    }
    return render_live(request, "items/list.html", "items/_results.html", ctx)


@login_required
def item_detail(request, pk):
    if not can_view_items(request.user):
        raise PermissionDenied
    item = _item_or_404(request, pk)
    ctx = {
        "item": item,
        "attributes": sorted((item.attributes or {}).items()),
        "can_edit": can_edit_items(request.user),
        "can_delete": can_delete_items(request.user),
    }
    ctx["vigil_host"] = host_for(item, request.user)
    ctx["vigil_suggestion"] = (
        suggest_host(item, request.user) if ctx["can_edit"] and ctx["vigil_host"] is None else None
    )
    ctx["vigil_down"] = bool(cache.get(DOWN_KEY))
    return render(request, "items/detail.html", ctx)


@login_required
@require_POST
def item_link_host(request, pk):
    if not can_edit_items(request.user):
        raise PermissionDenied
    item = _item_or_404(request, pk)
    host_id = (request.POST.get("host_id") or "").strip()[:64]
    if not host_id:
        item.vigil_host_id = ""
        item.save(update_fields=["vigil_host_id", "updated_at"])
        messages.success(request, "Vigil host cleared.")
        return redirect(item)

    client = get_client()
    label = host_id
    if client is not None:
        # A host Vigil does not have cannot be linked. An unreachable Vigil
        # refuses a new id too; only the id this Item already carries survives
        # it, so an outage cannot quietly drop a link.
        known = host_id == item.vigil_host_id
        try:
            found = client.detail("host", host_id)
            if found is None and not known:
                messages.error(request, "No Vigil host with that id.")
                return redirect(item)
        except VigilUnavailable as exc:
            if not known:
                messages.error(request, str(exc))
                return redirect(item)
            found = None
        if isinstance(found, dict):
            label = str(found.get("label") or "").strip() or host_id

    item.vigil_host_id = host_id
    item.save(update_fields=["vigil_host_id", "updated_at"])
    messages.success(request, f"Linked to Vigil host {label}.")
    return redirect(item)


@login_required
def item_create(request):
    if not can_edit_items(request.user):
        raise PermissionDenied
    form = ItemForm(request.POST or None, organization=request.organization)
    if request.method == "POST" and form.is_valid():
        kind = form.cleaned_data["kind"]
        # The connection is looked up once, so the answer cannot change
        # between the question and the write it authorises.
        client = vigil_client.get_client() if can_write_devices() else None
        if kind.is_device_like and client is not None:
            return _create_in_vigil(request, form, client)

        item = form.save()
        messages.success(request, f"Dynamic Item “{item.name}” created.")
        return redirect(item.get_absolute_url())
    return render_form(request, "New Dynamic Item", form, "Create Dynamic Item")


def _create_in_vigil(request, form, client):
    """A device-like item is created in Vigil; Jackil keeps no row for it.

    A refusal leaves the same form on screen with Vigil's own reasons and the
    answers still in it — nothing was saved either way, so what Vigil objected
    to can be fixed and sent again.
    """
    try:
        client.create_device(device_payload(form.save(commit=False)))
    except (VigilRejected, VigilUnavailable) as failure:
        for line in error_lines(failure.errors) if isinstance(failure, VigilRejected) else []:
            form.add_error(None, line)
        messages.error(request, f"Vigil could not take it right now: {failure}. Nothing was saved.")
        return render_form(request, "New Dynamic Item", form, "Create Dynamic Item")

    name = form.cleaned_data["name"]
    messages.success(request, f"Created “{name}” in Vigil.")
    return redirect(f"{reverse('items:item_list')}?kind=vigil-device")


@login_required
def item_edit(request, pk):
    if not can_edit_items(request.user):
        raise PermissionDenied
    item = _item_or_404(request, pk)
    form = ItemForm(request.POST or None, instance=item, organization=request.organization)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"Dynamic Item “{item.name}” updated.")
        return redirect(item.get_absolute_url())
    return render_form(request, f"Edit {item.name}", form, "Save Changes")


@login_required
def item_delete(request, pk):
    if not can_delete_items(request.user):
        raise PermissionDenied
    item = _item_or_404(request, pk)
    if request.method == "POST":
        name = item.name
        item.delete()
        messages.success(request, f"Dynamic Item “{name}” deleted.")
        return redirect("items:item_list")
    return render(
        request,
        "items/confirm_delete.html",
        {"item": item, "cancel_url": item.get_absolute_url()},
    )


@login_required
def kind_list(request):
    if not can_manage_kinds(request.user):
        raise PermissionDenied
    form = ItemKindForm(request.POST or None, organization=request.organization)
    if request.method == "POST" and form.is_valid():
        kind = form.save()
        messages.success(request, f"Kind “{kind.name}” added.")
        return redirect("items:kind_list")
    ctx = {
        "kinds": ItemKind.objects.for_org(request.organization).annotate(item_count=Count("items")),
        "form": form,
    }
    return render(request, "items/kinds.html", ctx)


@login_required
def kind_delete(request, pk):
    if not can_manage_kinds(request.user):
        raise PermissionDenied
    kind = get_object_or_404(ItemKind.objects.for_org(request.organization), pk=pk)
    if request.method == "POST":
        if kind.items.exists():
            messages.error(request, f"“{kind.name}” still has Dynamic Items. Move them first.")
        else:
            kind.delete()
            messages.success(request, f"Kind “{kind.name}” deleted.")
        return redirect("items:kind_list")
    return redirect("items:kind_list")


def render_form(request, title, form, submit_label):
    return render(
        request,
        "items/form.html",
        {"title": title, "form": form, "submit_label": submit_label},
    )
