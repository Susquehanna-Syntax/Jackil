"""Merging tickets, and splitting one in two (issue #52).

Merging moves a conversation to where other people may read it: the requester
of the ticket that stays, and everybody on its CC. So tickets of different
people are only merged when the agent says that they may read each other's.
"""

from django.core.exceptions import ValidationError
from django.db import transaction

from apps.inbox.email_service import recipient_for

from .models import Attachment, Ticket, TicketMessage
from .recipients import clean_addresses, join_addresses, split_addresses
from .services import CLOSED_STATUSES, change_status_and_priority, record_system_event
from .signals import deferred_ticket_created

#: So one mistake does not join half the list.
MAX_TICKETS = 20


class CannotMerge(Exception):
    """The tickets stay as they are; the message says why."""


class CannotSplit(Exception):
    """The ticket stays as it is; the message says why."""


def requesters_differ(tickets):
    people = {(t.created_by_id, recipient_for(t).strip().casefold()) for t in tickets}
    return len(people) > 1


def readers_after(target, sources):
    """Who gets the replies besides the requester once they are merged."""
    addresses = split_addresses(target.cc)
    for ticket in sources:
        addresses += [recipient_for(ticket).strip().lower(), *split_addresses(ticket.cc)]
    own = recipient_for(target).strip().lower()
    return [a for a in dict.fromkeys(addresses) if a and a != own]


def merge_tickets(target, sources, actor, *, share=False):
    """Move the conversations of *sources* to *target* and close them."""
    wanted = {ticket.pk for ticket in sources}
    with transaction.atomic():
        rows = Ticket.objects.filter(pk__in={target.pk, *wanted}).order_by("pk")
        locked = {ticket.pk: ticket for ticket in rows.select_for_update()}
        target = locked.pop(target.pk, target)
        sources = list(locked.values())
        _check_merge(target, sources, wanted, share)
        try:
            target.cc = join_addresses(
                clean_addresses(join_addresses(readers_after(target, sources)))
            )
        except ValidationError as exc:
            raise CannotMerge(f"Too many people would get the replies. {exc.messages[0]}") from exc
        target.save(update_fields=["cc", "updated_at"])
        for source in sources:
            _move_everything(source, target, actor)
    return target


def _check_merge(target, sources, wanted, share):
    if not sources or target.pk in wanted or len(sources) != len(wanted):
        raise CannotMerge("Choose at least two different tickets.")
    if len(sources) >= MAX_TICKETS:
        raise CannotMerge(f"At most {MAX_TICKETS} tickets can be merged at once.")
    everything = [target, *sources]
    if len({ticket.organization_id for ticket in everything}) > 1:
        raise CannotMerge("Tickets of different organizations cannot be merged.")
    for ticket in everything:
        if ticket.merged_into_id:
            raise CannotMerge(f"{ticket.display_key} was merged already.")
    if target.status in CLOSED_STATUSES and any(s.status not in CLOSED_STATUSES for s in sources):
        raise CannotMerge(
            f"{target.display_key} is finished, but another one is still open. "
            "Keep the open one, or reopen it first."
        )
    if requesters_differ(everything) and not share:
        raise CannotMerge(
            "These tickets are from different people. Confirm that they may read each other's."
        )


def _move_everything(source, target, actor):
    from apps.timetracking.models import TimeEntry

    moved = source.messages.exclude(kind="system")
    # An email's text is its first message already; other tickets have it only
    # in the description.
    if source.description.strip() and not moved.filter(body=source.description).exists():
        TicketMessage.objects.create(
            ticket=target,
            author=source.created_by,
            kind="reply",
            body=source.description,
            is_public=True,
            created_at=source.created_at,
        )
    Attachment.objects.filter(ticket=source).exclude(message__kind="system").update(ticket=target)
    moved.update(ticket=target)
    TimeEntry.objects.filter(ticket=source).update(ticket=target)
    target.tags.add(*source.tags.all())
    # Whoever worked on it hears how it goes on.
    target.watchers.add(*source.watchers.all(), *source.assigned_users.all())
    # A chain of merges points straight to its end.
    source.merged_from.update(merged_into=target)
    if target.parent_id == source.pk:
        target.parent = None if source.parent_id == target.pk else source.parent
        target.save(update_fields=["parent", "updated_at"])
    source.children.exclude(pk=target.pk).update(parent=target)
    source.merged_into, source.parent = target, None
    source.save(update_fields=["merged_into", "parent", "updated_at"])
    record_system_event(source, actor, f"Merged into {target.display_key}")
    record_system_event(target, actor, f"Merged {source.display_key} “{source.title}” into this")
    change_status_and_priority(source, actor, status="closed")


def split_ticket(ticket, message_ids, actor, title):
    """Move messages to a new ticket for the same requester. Returns it."""
    title = title.strip()
    if not title:
        raise CannotSplit("Give the new ticket a title.")
    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket.pk)
        if ticket.merged_into_id:
            raise CannotSplit(f"{ticket.display_key} was merged into another ticket.")
        found = ticket.messages.exclude(kind="system").filter(pk__in=message_ids)
        found = list(found.order_by("created_at", "pk"))
        if not found:
            raise CannotSplit("Choose the messages to move.")
        # The customer reads the description, so never from a note.
        public = next((m.body for m in found if m.is_public and m.body.strip()), "")
        # Rules for new tickets see it with its messages.
        with deferred_ticket_created():
            new = Ticket.objects.create(
                title=title[:255],
                description=public or f"Split from {ticket.display_key}",
                organization=ticket.organization,
                priority=ticket.priority,
                ticket_type=ticket.ticket_type,
                department=ticket.department,
                created_by=ticket.created_by,
                requester_email=ticket.requester_email,
                logged_by=actor,
                assigned_to=ticket.assigned_to,
                inbox=ticket.inbox,
                source=ticket.source,
            )
            new.assigned_users.set(ticket.assigned_users.all())
            new.tags.set(ticket.tags.all())
            ids = [message.pk for message in found]
            Attachment.objects.filter(message__in=ids).update(ticket=new)
            TicketMessage.objects.filter(pk__in=ids).update(ticket=new)
            record_system_event(new, actor, f"Split from {ticket.display_key}")
            count = f"{len(found)} message{'' if len(found) == 1 else 's'}"
            record_system_event(ticket, actor, f"Moved {count} to {new.display_key}")
    return new
