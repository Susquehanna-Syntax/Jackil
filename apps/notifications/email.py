from django.template.loader import render_to_string
from django.utils import timezone

from apps.inbox.email_service import inbox_for, is_own_inbox
from apps.inbox.models import OutboundEmail
from apps.licensing import service as licensing
from apps.tenancy.access import STAFF_ROLES, staff_of
from apps.tenancy.addresses import mailed_url

#: The notices staff can turn off in their profile (#45).
EMAIL_EVENTS = {
    "assigned": "a ticket is assigned to me",
    "approval": "a ticket waits for my approval",
    "customer_reply": "a customer answers on my ticket",
    "unassigned": "a new ticket in my department has nobody",
    "sla_warning": "an SLA target of my ticket, or of one nobody has, is near",
    "follow_up": "a follow-up of mine is due",
    "quote_answer": "a client answers a quote of mine",
    "contract": "a contract runs low on hours or is about to end",
    "invoice": "an invoice is ready to be checked",
}


def email_events():
    """The notices this Jackil sends: some are only for the CRM."""
    skipped = (
        set()
        if licensing.has_feature("crm")
        else {"follow_up", "quote_answer", "contract", "invoice"}
    )
    return {event: label for event, label in EMAIL_EVENTS.items() if event not in skipped}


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
    subject, body = render_notice(event, {**context, "ticket": ticket})
    return queue_notice(ticket, recipient_email, subject, body) is not None


def render_notice(event, context):
    """The subject and body of an event's template."""
    rendered = render_to_string(f"notifications/email/{event}.txt", context)
    subject, _, body = rendered.strip("\n").partition("\n\n")
    return subject, body.strip("\n")


def queue_notice(ticket, recipient_email, subject, body):
    """Queue an automatic email about a ticket. Returns the outbox row, or None
    if it was skipped (see send_event_email)."""
    # Plus-address so an answer to the notice threads back onto the ticket.
    inbox = inbox_for(ticket)
    reply_to = {"Reply-To": inbox.reply_to_address(ticket)} if inbox else {}
    return queue_mail(inbox, recipient_email, subject, body, reply_to)


def queue_mail(inbox, recipient_email, subject, body, headers=None, **fields):
    """Queue an automatic email from *inbox*, with any other *fields* of the row.
    Returns the row, or None if it was skipped (see send_event_email)."""
    recipient = (recipient_email or "").strip()
    if inbox is None or not recipient or is_own_inbox(recipient):
        return None
    return OutboundEmail.objects.create(
        inbox=inbox,
        to_addr=recipient,
        # A title taken from an email can carry a line break, which no header may.
        subject=" ".join(subject.split())[:255],
        body=body,
        # RFC 3834: tells autoresponders not to answer.
        headers={**(headers or {}), "Auto-Submitted": "auto-generated"},
        next_attempt_at=timezone.now(),
        **fields,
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


def email_approval(ticket, people, actor=None):
    """Ask *people* to approve the ticket."""
    url = mailed_url(ticket.organization, "tickets:ticket_detail", pk=ticket.pk)
    staff = [person for person in people if person.role in STAFF_ROLES]
    _email_staff("approval", ticket, staff, {"url": url}, actor=actor)
    # To a customer without the ticket's reply address: what they answer would
    # be read by the requester.
    subject, body = render_notice("approval", {"ticket": ticket, "url": url})
    for person in people:
        if person.role not in STAFF_ROLES and wants(person, "approval"):
            queue_mail(inbox_for(ticket), person.email, subject, body)


def email_unassigned(ticket):
    """Tell the department about a new ticket nobody has: its members, or every
    agent when it has none."""
    staff = staff_of(ticket.organization).filter(is_active=True)
    members = staff.filter(departments=ticket.department)
    _email_staff("unassigned", ticket, members or staff.filter(role="agent"), {})


def email_sla_warning(ticket, people, targets):
    """Tell *people* which targets of the ticket are near."""
    url = mailed_url(ticket.organization, "tickets:ticket_detail", pk=ticket.pk)
    _email_staff("sla_warning", ticket, people, {"targets": targets, "url": url})


def email_assignees(ticket, author):
    """Tell everyone assigned to the ticket that the customer answered."""
    name = (author.get_full_name() or author.username) if author else "The customer"
    assignees = [ticket.assigned_to] if ticket.assigned_to_id else []
    people = [*assignees, *ticket.assigned_users.all()]
    _email_staff("customer_reply", ticket, people, {"author_name": name}, actor=author)
