"""Pages about more than one ticket: bulk changes, merging, splitting,
parents, and who else is looking (issue #52). For staff."""

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from functools import wraps
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.http import HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.tenancy.access import staff_of

from . import permissions
from .family import NotAParent, open_children, set_parent
from .merge import (
    MAX_TICKETS,
    CannotMerge,
    CannotSplit,
    merge_tickets,
    readers_after,
    requesters_differ,
    split_ticket,
)
from .models import Tag, Ticket, TicketPresence
from .services import CLOSED_STATUSES, assign_to, change_status_and_priority
from .views import _ticket_or_404, notify_requester_resolution

MAX_BULK = 200
#: The page says every 30 seconds that it is still open.
SEEN_SECONDS = 60


def staff_page(view):
    @wraps(view)
    @login_required
    def page(request, *args, **kwargs):
        if not permissions.can_manage_ticket(request.user):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return page


def _ids(values):
    """The posted numbers, each once and in their order."""
    return list(dict.fromkeys(int(v) for v in values if v.isdecimal() and len(v) < 19))


def ticket_by_key(organization, text):
    """The ticket somebody typed the number of: "TKT-12", or just "12"."""
    text = text.strip().lstrip("#")
    if text.isdecimal():
        text = f"{organization.ticket_key_prefix}-{int(text)}" if len(text) < 19 else ""
    return Ticket.objects.for_org(organization).filter(key__iexact=text).first() if text else None


@dataclass
class _BulkChange:
    """What the list asked for, once every value was checked. Blank is "no change"."""

    ids: list
    status: str
    priority: str
    person: object
    tags: list


def _list_page(request):
    return f"{reverse('tickets:ticket_list')}?{request.POST.get('query', '')}"


def _read_bulk_change(request):
    """The change, or else what to answer with: ``(change, None)`` or ``(None, answer)``."""
    ids = _ids(request.POST.getlist("ids"))
    if len(ids) > MAX_BULK:
        return None, HttpResponseBadRequest(f"At most {MAX_BULK} tickets at once.")
    status, priority = request.POST.get("status", ""), request.POST.get("priority", "")
    if status and status not in dict(Ticket.PICKABLE_STATUSES):
        return None, HttpResponseBadRequest("Unknown status.")
    if priority and priority not in dict(Ticket.PRIORITY_CHOICES):
        return None, HttpResponseBadRequest("Unknown priority.")
    person = None
    if assignee := request.POST.get("assign", ""):
        people = staff_of(request.organization).filter(is_active=True)
        person = people.filter(pk__in=_ids([assignee])).first()
        if person is None:
            return None, HttpResponseBadRequest("Unknown assignee.")
    tags = Tag.from_text(request.POST.get("tag", ""))
    if not ids or not (status or priority or person or tags):
        messages.error(request, "Choose tickets, and what to change.")
        return None, redirect(_list_page(request))
    return _BulkChange(ids, status, priority, person, tags), None


def _change_one(ticket, change, actor):
    """Change one ticket. Returns "changed", or why it was left alone: it was
    "merged" into another, or is one of the "parents" with open child tickets."""
    if ticket.merged_into_id:
        return "merged"
    finishes = change.status in CLOSED_STATUSES and ticket.status not in CLOSED_STATUSES
    if finishes and open_children(ticket):
        return "parents"
    if change.tags:
        ticket.tags.add(*change.tags)
    if change.person and ticket.assigned_to != change.person:
        assign_to(ticket, change.person, actor, tell=False)
    change_status_and_priority(ticket, actor, status=change.status, priority=change.priority)
    if finishes:
        notify_requester_resolution(ticket, actor)
    return "changed"


@staff_page
@require_POST
def ticket_bulk(request):
    """Change the checked tickets of the list."""
    change, answer = _read_bulk_change(request)
    if change is None:
        return answer

    tickets = Ticket.objects.for_org(request.organization).filter(pk__in=change.ids)
    # Children before their parents (False sorts before True): together they can all be closed.
    tickets = sorted(tickets, key=lambda ticket: ticket.parent_id is None)
    outcomes, given = Counter(), []
    with transaction.atomic():
        for ticket in tickets:
            is_new_to_them = change.person and ticket.assigned_to != change.person
            outcome = _change_one(ticket, change, request.user)
            outcomes[outcome] += 1
            if outcome == "changed" and is_new_to_them:
                given.append(ticket)
        _tell_assignee(change.person, given, request)
    changed = outcomes["changed"]
    messages.success(request, f"{changed} ticket{'' if changed == 1 else 's'} updated.")
    if outcomes["merged"]:
        messages.warning(request, f"{outcomes['merged']} skipped: merged into another ticket.")
    if outcomes["parents"]:
        messages.warning(request, f"{outcomes['parents']} skipped: they have open child tickets.")
    return redirect(_list_page(request))


def _tell_assignee(person, tickets, request):
    """One notice, however many tickets they were given."""
    from apps.notifications.service import notify

    if len(tickets) == 1:
        verb = f"You were assigned to “{tickets[0].title}”"
        notify(person, verb, actor=request.user, ticket=tickets[0])
    elif tickets:
        notify(
            person,
            f"You were assigned to {len(tickets)} tickets",
            actor=request.user,
            organization=request.organization,
            link=f"{reverse('tickets:ticket_list')}?assigned=mine",
        )


@staff_page
def ticket_merge(request):
    """Choose which ticket stays; the others are merged into it."""
    sent = request.POST if request.method == "POST" else request.GET
    ids = _ids(sent.getlist("ids"))
    if typed := request.GET.get("add", "").strip():
        found = ticket_by_key(request.organization, typed)
        if found is None:
            messages.error(request, f"There is no ticket {typed}.")
        elif found.pk not in ids:
            ids.append(found.pk)
    if len(ids) > MAX_TICKETS:
        messages.error(request, f"At most {MAX_TICKETS} tickets can be merged at once.")
        ids = ids[:MAX_TICKETS]
    mine = Ticket.objects.for_org(request.organization).select_related("created_by", "department")
    found = mine.in_bulk(ids)
    tickets = [found[pk] for pk in ids if pk in found]

    if request.method == "POST":
        target = next((t for t in tickets if str(t.pk) == request.POST.get("target")), None)
        try:
            if target is None:
                raise CannotMerge("Choose which ticket stays.")
            others = [ticket for ticket in tickets if ticket != target]
            merge_tickets(target, others, request.user, share=bool(request.POST.get("share")))
        except CannotMerge as exc:
            messages.error(request, str(exc))
            back = urlencode([("ids", ticket.pk) for ticket in tickets])
            return redirect(f"{reverse('tickets:ticket_merge')}?{back}")
        keys = ", ".join(ticket.display_key for ticket in others)
        messages.success(request, f"Merged {keys} into {target.display_key}.")
        return redirect("tickets:ticket_detail", pk=target.pk)

    ctx = {
        "tickets": tickets,
        "differ": requesters_differ(tickets),
        "readers": readers_after(tickets[0], tickets[1:]) if tickets else [],
        # The oldest one that can stay.
        "suggested": min(
            (t for t in tickets if t.status not in CLOSED_STATUSES and not t.merged_into_id),
            key=lambda ticket: ticket.pk,
            default=None,
        ),
    }
    return render(request, "tickets/merge.html", ctx)


@staff_page
def ticket_split(request, pk):
    """Move some of the conversation to a new ticket."""
    ticket = _ticket_or_404(request, pk)
    if request.method == "POST":
        try:
            new = split_ticket(
                ticket,
                _ids(request.POST.getlist("messages")),
                request.user,
                request.POST.get("title", ""),
            )
        except CannotSplit as exc:
            messages.error(request, str(exc))
            return redirect("tickets:ticket_split", pk=pk)
        messages.success(request, f"Ticket {new.display_key} created from {ticket.display_key}.")
        return redirect("tickets:ticket_detail", pk=new.pk)
    thread = ticket.messages.exclude(kind="system").select_related("author")
    ctx = {"ticket": ticket, "thread": thread.prefetch_related("attachments")}
    return render(request, "tickets/split.html", ctx)


@staff_page
@require_POST
def ticket_parent(request, pk):
    """Put the ticket under another one, or under none."""
    ticket = _ticket_or_404(request, pk)
    typed = request.POST.get("parent", "").strip()
    parent = ticket_by_key(request.organization, typed) if typed else None
    try:
        if typed and parent is None:
            raise NotAParent(f"There is no ticket {typed}.")
        set_parent(ticket, parent, request.user)
    except NotAParent as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, f"Ticket {ticket.display_key} updated.")
    return redirect("tickets:ticket_detail", pk=pk)


@staff_page
@require_POST
def ticket_presence(request, pk):
    """Note that this person has the ticket open; answer who else does."""
    ticket = _ticket_or_404(request, pk)
    now = timezone.now()
    # One statement: every open ticket page writes here, some at the same moment.
    TicketPresence.objects.bulk_create(
        [TicketPresence(ticket=ticket, user=request.user, last_seen=now)],
        update_conflicts=True,
        unique_fields=["ticket", "user"],
        update_fields=["last_seen"],
    )
    TicketPresence.objects.filter(last_seen__lt=now - timedelta(hours=1)).delete()
    others = ticket.presence.filter(last_seen__gte=now - timedelta(seconds=SEEN_SECONDS))
    others = others.exclude(user=request.user).select_related("user").order_by("user__username")
    names = [row.user.get_full_name() or row.user.username for row in others]
    return JsonResponse({"viewers": names})
