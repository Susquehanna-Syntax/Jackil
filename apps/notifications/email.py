from django.template.loader import render_to_string
from django.utils import timezone

from apps.inbox.email_service import inbox_for, is_own_inbox
from apps.inbox.models import OutboundEmail
from apps.tenancy.access import staff_of

#: The notices staff can turn off in their profile (#45).
EMAIL_EVENTS = {
    "assigned": "a ticket is assigned to me",
    "customer_reply": "a customer answers on my ticket",
    "unassigned": "a new ticket in my department has nobody",
}


def wants(user, event):
    """Whether *user* wants these emails. They are on until turned off."""
    return (user.preferences.get("email") or {}).get(event, True)


def send_event_email(event, ticket, recipient_email, context):
    """Queue a plain-text notice about a ticket event in the outbox. The
    template ``notifications/email/<event>.txt`` carries the subject on its
    first line, a blank line, then the body.

    Returns True if queued, False if skipped: no inbox, no recipient, or a
    recipient that is one of Jackil's own inboxes (its mail would come back in
    as a ticket reply, forever)."""
    rendered = render_to_string(f"notifications/email/{event}.txt", {**context, "ticket": ticket})
    subject, _, body = rendered.strip("\n").partition("\n\n")
    return queue_notice(ticket, recipient_email, subject, body.strip("\n")) is not None


def queue_notice(ticket, recipient_email, subject, body):
    """Queue an automatic email about a ticket. Returns the outbox row, or None
    if it was skipped (see send_event_email)."""
    inbox = inbox_for(ticket)
    recipient = (recipient_email or "").strip()
    if inbox is None or not recipient or is_own_inbox(recipient):
        return None
    return OutboundEmail.objects.create(
        inbox=inbox,
        to_addr=recipient,
        # A title taken from an email can carry a line break, which no header may.
        subject=" ".join(subject.split())[:255],
        body=body,
        headers={
            # Plus-address so an answer to the notice threads back onto the ticket.
            "Reply-To": inbox.reply_to_address(ticket),
            # RFC 3834: tells autoresponders not to answer.
            "Auto-Submitted": "auto-generated",
        },
        next_attempt_at=timezone.now(),
    )


def _email_staff(event, ticket, people, context, *, actor=None):
    """One email per mailbox, to those who want it and never to *actor*."""
    seen = {(actor.email or "").strip().casefold()} if actor else set()
    for user in people:
        address = (user.email or "").strip().casefold()
        if not user.is_active or address in seen or not wants(user, event):
            continue
        seen.add(address)
        send_event_email(event, ticket, user.email, context)


def email_assigned(ticket, people, actor=None):
    """Tell *people* the ticket is theirs now."""
    _email_staff("assigned", ticket, people, {}, actor=actor)


def email_unassigned(ticket):
    """Tell the department about a new ticket nobody has: its members, or every
    agent when it has none."""
    staff = staff_of(ticket.organization).filter(is_active=True)
    members = staff.filter(departments=ticket.department)
    _email_staff("unassigned", ticket, members or staff.filter(role="agent"), {})


def email_assignees(ticket, author):
    """Tell everyone assigned to the ticket that the customer answered."""
    name = (author.get_full_name() or author.username) if author else "The customer"
    assignees = [ticket.assigned_to] if ticket.assigned_to_id else []
    people = [*assignees, *ticket.assigned_users.all()]
    _email_staff("customer_reply", ticket, people, {"author_name": name}, actor=author)
