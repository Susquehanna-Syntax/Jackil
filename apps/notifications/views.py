"""Your notifications: what is new, everything so far, and which come by email."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST

from apps.tenancy.access import STAFF_ROLES
from apps.tenancy.addresses import path_in
from apps.ui.live import render_live

from .email import email_events, wants
from .service import visible_notes

PER_PAGE = 50


def _tabs(request, active, unread=None):
    url = reverse("notifications:list")
    if unread is None:
        unread = visible_notes(request).filter(is_read=False).count()
    # On the list the first two only filter it, without loading the page again.
    live = active != "email"
    tabs = [
        {
            "label": _("Unread"),
            "url": url,
            "active": active == "unread",
            "value": "" if live else None,
            "count": unread,
            "colour": "rose",
        },
        {
            "label": _("All"),
            "url": f"{url}?show=all",
            "active": active == "all",
            "value": "all" if live else None,
            "colour": "lav",
        },
    ]
    if request.user.role in STAFF_ROLES:
        tabs.append(
            {
                "label": _("Emails to me"),
                "url": reverse("notifications:email"),
                "active": active == "email",
                "colour": "sky",
            }
        )
    return tabs


@login_required
def notifications_list(request):
    everything = visible_notes(request)
    unread = everything.filter(is_read=False)
    show = "all" if request.GET.get("show") == "all" else ""
    search = request.GET.get("search", "").strip()
    notes = everything if show else unread
    if search:
        notes = notes.filter(
            Q(verb__icontains=search)
            | Q(ticket__title__icontains=search)
            | Q(actor__username__icontains=search)
            | Q(actor__first_name__icontains=search)
            | Q(actor__last_name__icontains=search)
        )
    page = Paginator(notes.select_related("actor", "ticket"), PER_PAGE).get_page(
        request.GET.get("page")
    )
    page.request = request  # for the pager's links
    count = unread.count()
    context = {
        "notes": page,
        "show": show,
        "search": search,
        "unread": count,
        "tabs": _tabs(request, show or "unread", count),
        "current_query": request.GET.urlencode(),
    }
    return render_live(request, "notifications/list.html", "notifications/_results.html", context)


@login_required
def notification_open(request, pk):
    note = get_object_or_404(visible_notes(request), pk=pk)
    note.is_read = True
    note.save(update_fields=["is_read"])
    if note.ticket_id:
        return redirect(
            path_in(request, note.ticket.organization, "tickets:ticket_detail", pk=note.ticket_id)
        )
    return redirect(note.link or "notifications:list")


@login_required
@require_POST
def notifications_bulk(request):
    """Do one thing to the ticked notifications, and go back to the same list."""
    ids = [value for value in request.POST.getlist("ids") if value.isdecimal() and len(value) < 19]
    chosen = visible_notes(request).filter(pk__in=ids)
    action = request.POST.get("action")
    count = chosen.count()
    if action in ("read", "unread"):
        chosen.update(is_read=action == "read")
    elif action == "delete":
        chosen.delete()
        words = ngettext("%d notification deleted.", "%d notifications deleted.", count) % count
        messages.success(request, words)
    query = request.POST.get("query", "")
    return redirect(reverse("notifications:list") + (f"?{query}" if query else ""))


@login_required
def notifications_read_all(request):
    if request.method == "POST":
        visible_notes(request).filter(is_read=False).update(is_read=True)
    return redirect("notifications:list")


@login_required
def notifications_email(request):
    """Which of them a member of staff also gets by email."""
    user = request.user
    if user.role not in STAFF_ROLES:
        raise Http404("Customers have no choices here.")
    if request.method == "POST":
        chosen = {event: f"email_{event}" in request.POST for event in email_events()}
        before = user.preferences.get("email") or {}
        user.preferences = {**user.preferences, "email": before | chosen}
        user.save(update_fields=["preferences"])
        messages.success(request, _("Saved."))
        return redirect("notifications:email")
    choices = [(event, label, wants(user, event)) for event, label in email_events().items()]
    context = {"email_choices": choices, "tabs": _tabs(request, "email")}
    return render(request, "notifications/email_choices.html", context)
