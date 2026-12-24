"""Domain services for tickets — message posting, attachments, system events.

Kept out of views so they are reusable from the web UI, the API, and email
ingestion, and are unit-testable in isolation.
"""

from django.conf import settings
from django.http import FileResponse, Http404
from django.utils import timezone

from .models import Attachment, Ticket, TicketEvent, TicketMessage, TicketRating
from .recipients import join_addresses

# Statuses in which a ticket counts as finished; entering one stamps closed_at.
CLOSED_STATUSES = ("resolved", "closed")


class AttachmentTooLarge(Exception):
    """Raised when an uploaded file exceeds MAX_ATTACHMENT_SIZE."""

    def __init__(self, name, size):
        self.name = name
        self.size = size
        super().__init__(f"{name} is too large ({size} bytes)")


def attachment_max_size():
    """The per-file cap shared by uploads, the API and email import."""
    return getattr(settings, "MAX_ATTACHMENT_SIZE", 25 * 1024 * 1024)


def add_attachments(ticket, message, files, uploaded_by=None):
    """Attach uploaded files to a ticket/message. ``files`` is a list of
    Django UploadedFile objects. Raises AttachmentTooLarge on oversize files,
    before any of them is stored."""
    max_size = attachment_max_size()
    files = [f for f in files if f]
    for f in files:
        if f.size and f.size > max_size:
            raise AttachmentTooLarge(f.name, f.size)
    created = []
    for f in files:
        created.append(
            Attachment.objects.create(
                ticket=ticket,
                message=message,
                file=f,
                original_name=f.name[:255],
                content_type=getattr(f, "content_type", "") or "",
                size=f.size or 0,
                uploaded_by=uploaded_by,
            )
        )
    return created


def post_message(ticket, author, body, kind="reply", files=None, is_public=None, bcc=()):
    """Create a TicketMessage and attach any files.

    ``is_public`` defaults to True for replies/outgoing email and False for
    notes/system events. Returns the created message.
    """
    if is_public is None:
        is_public = kind in ("reply", "incoming_email", "outgoing_email")
    message = TicketMessage.objects.create(
        ticket=ticket,
        author=author,
        kind=kind,
        body=body or "",
        is_public=is_public,
        bcc=join_addresses(bcc),
    )
    if files:
        add_attachments(ticket, message, files, uploaded_by=author)
    if kind in ("reply", "incoming_email"):
        from .events import ticket_replied

        ticket_replied.send(sender=Ticket, ticket=ticket, author=author, message=message, kind=kind)
        from apps.notifications.service import notify_ticket_participants

        notify_ticket_participants(
            ticket, f'New reply on "{ticket.title}"', actor=author, exclude=[author]
        )
    return message


def record_system_event(ticket, actor, text):
    """Record an internal audit event on the ticket timeline (agents only).

    Issue #31: system events are short phrases, so a trailing period is
    stripped here as a single choke point for every call site.
    """
    # One period only: an ellipsis ("waiting on the vendor...") is meant.
    if text.endswith(".") and not text.endswith(".."):
        text = text[:-1]
    return TicketMessage.objects.create(
        ticket=ticket,
        author=actor,
        kind="system",
        body=text,
        is_public=False,
    )


def set_assignees(ticket, people, actor):
    """Make *people* (ids) the ticket's assignees, and tell those who are new."""
    from apps.accounts.models import User
    from apps.notifications.email import email_assigned
    from apps.notifications.service import notify

    before, after = set(ticket.assigned_users.values_list("pk", flat=True)), set(people)
    if after == before:
        return
    usernames = ticket.assigned_users.order_by("username").values_list("username", flat=True)
    old_usernames = ", ".join(usernames.all())
    ticket.assigned_users.set(after)
    record_event(
        ticket, actor, "assignees", "assigned_users", old_usernames, ", ".join(usernames.all())
    )
    names = (
        ", ".join(u.get_full_name() or u.username for u in ticket.assigned_users.all()) or "no one"
    )
    record_system_event(ticket, actor, f"Assignees set to {names}")
    added = User.objects.filter(pk__in=after - before)
    if added:
        email_assigned(ticket, added, actor)
        notify(added, f"You were assigned to “{ticket.title}”", actor=actor, ticket=ticket)


def add_assignee(ticket, person, actor):
    set_assignees(ticket, {person.pk, *ticket.assigned_users.values_list("pk", flat=True)}, actor)


def assign_to(ticket, person, actor, *, tell=True):
    """Make *person* the ticket's lead and only assignee."""
    from apps.notifications.email import email_assigned
    from apps.notifications.service import notify

    previous = ticket.assigned_to
    ticket.assigned_to = person
    # An M2M write on an unsaved row is buffered and then dropped by
    # save(), so the row has to exist before set().
    ticket.save()
    ticket.assigned_users.set([person])
    if person != previous:
        record_event(
            ticket,
            actor,
            "assignee",
            "assigned_to",
            previous.username if previous else "",
            person.username,
        )
    record_system_event(ticket, actor, f"Assigned to {person.get_full_name() or person.username}")
    if tell:
        email_assigned(ticket, [person], actor)
        notify(person, f"You were assigned to “{ticket.title}”", actor=actor, ticket=ticket)


def rate_ticket(ticket, score, **values):
    """Store the requester's rating, over the one they gave before."""
    from .events import ticket_rated

    rating, _ = TicketRating.objects.update_or_create(
        ticket=ticket, defaults={"score": score, "created_by": ticket.created_by, **values}
    )
    ticket_rated.send(sender=Ticket, ticket=ticket, rating=rating)
    return rating


def attachment_response(attachment):
    """The file as a download; a 404 when it is gone from the disk."""
    try:
        return FileResponse(
            attachment.file.open("rb"), as_attachment=True, filename=attachment.original_name
        )
    except FileNotFoundError as exc:
        raise Http404 from exc


def record_type_change(ticket, actor, old_type):
    """Note that the ticket used to be of *old_type*, if it was."""
    if ticket.ticket_type != old_type:
        record_event(ticket, actor, "type", "type", old_type, ticket.ticket_type)


def record_event(ticket, actor, kind, field, old, new):
    """Store one structured change (who, what field, from, to).

    Values are clipped to the column width: a long value must not fail the
    write on PostgreSQL, which enforces VARCHAR(255) where SQLite does not.
    Sends no signals.
    """
    return TicketEvent.objects.create(
        ticket=ticket,
        actor=actor,
        kind=kind,
        field=field,
        old_value=str(old or "")[:255],
        new_value=str(new or "")[:255],
    )


def _check_status(ticket, status, old_status):
    """Raise ValueError when the ticket may not get this status."""
    if not status or status == old_status:
        return
    if status not in dict(Ticket.STATUS_CHOICES):
        raise ValueError(f"Invalid status: {status}")
    if status == "awaiting_approval" and not ticket.approvals.filter(status="pending").exists():
        raise ValueError("Nobody was asked to approve this ticket.")
    if ticket.merged_into_id and status != "closed":
        raise ValueError("A merged ticket stays closed.")


def _check_priority(ticket, priority, old_priority):
    if priority and priority != old_priority and priority not in dict(Ticket.PRIORITY_CHOICES):
        raise ValueError(f"Invalid priority: {priority}")


def _apply_priority_change(ticket, actor, priority):
    """Set it and write the history. The caller saves the ticket."""
    record_system_event(
        ticket,
        actor,
        f"Priority changed from {ticket.get_priority_display()} to "
        f"{dict(Ticket.PRIORITY_CHOICES)[priority]}.",
    )
    ticket.priority = priority


def _apply_status_change(ticket, actor, status, old_status):
    """Set it, with when the ticket closed, and write the history. The caller saves."""
    record_system_event(
        ticket,
        actor,
        f"Status changed from {ticket.get_status_display()} to "
        f"{dict(Ticket.STATUS_CHOICES)[status]}.",
    )
    was_closed = old_status in CLOSED_STATUSES
    is_closed = status in CLOSED_STATUSES
    if is_closed and not was_closed:
        ticket.closed_at = timezone.now()
    elif was_closed and not is_closed:
        ticket.closed_at = None
    ticket.status = status


def _announce_priority(ticket, actor, old_priority, priority, automated):
    from .events import ticket_priority_changed

    ticket_priority_changed.send(
        sender=Ticket,
        ticket=ticket,
        actor=actor,
        old_priority=old_priority,
        new_priority=priority,
        automated=automated,
    )


def _announce_status(ticket, actor, old_status, status, automated):
    from .events import ticket_status_changed

    ticket_status_changed.send(
        sender=Ticket,
        ticket=ticket,
        actor=actor,
        old_status=old_status,
        new_status=status,
        automated=automated,
    )


def change_status_and_priority(
    ticket, actor, *, status=None, priority=None, automated=False
) -> tuple[bool, bool]:
    """Apply a status and/or priority change the one way every path must.

    Validates against ``Ticket.STATUS_CHOICES`` / ``Ticket.PRIORITY_CHOICES``
    (raises ``ValueError`` naming the bad value), records a system event per
    change, sets ``closed_at`` only on the transition into resolved/closed and
    clears it on the transition out, saves, and sends
    ``ticket_priority_changed`` / ``ticket_status_changed`` after the save.
    Returns ``(status_changed, priority_changed)``. Does nothing for a value
    equal to the current one, or for a blank/absent one — callers pass form
    fields straight through and a missing field means "no change"; a partial
    update (PATCH with only one of the two) changes just that one.

    Callers may have changed other fields on the same instance before calling;
    the service's single ``save()`` persists them too.
    """
    old_status = ticket.status
    old_priority = ticket.priority
    _check_status(ticket, status, old_status)
    _check_priority(ticket, priority, old_priority)

    status_changed = priority_changed = False
    if priority and priority != old_priority:
        _apply_priority_change(ticket, actor, priority)
        priority_changed = True
    if status and status != old_status:
        _apply_status_change(ticket, actor, status, old_status)
        status_changed = True

    ticket.save()
    if priority_changed:
        _announce_priority(ticket, actor, old_priority, priority, automated)
    if status_changed:
        _announce_status(ticket, actor, old_status, status, automated)
    return status_changed, priority_changed
