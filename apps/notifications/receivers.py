from django.conf import settings
from django.dispatch import receiver

from apps.inbox.email_service import recipient_for, send_ticket_reply
from apps.tenancy.access import STAFF_ROLES
from apps.tickets.csat_links import rating_links
from apps.tickets.events import ticket_created, ticket_replied, ticket_status_changed
from config.features import feature_enabled

from .email import email_assignees, email_unassigned, send_event_email


def _is_staff(user):
    return user is not None and user.role in STAFF_ROLES


def _is_requester(ticket, user):
    """Whether mail to the ticket's requester would land in this user's own
    mailbox. The requester can differ from the ticket's creator: staff open
    tickets on a customer's behalf."""
    address = (user.email or "").strip().casefold()
    return bool(address) and address == recipient_for(ticket).strip().casefold()


@receiver(ticket_created)
def email_on_create(sender, ticket, **kwargs):
    """Runs after the automation rules, whose app is loaded first: a ticket one
    of them assigned is not unassigned."""
    if ticket.department_id and not ticket.assigned_to_id and not ticket.assigned_users.exists():
        email_unassigned(ticket)


@receiver(ticket_status_changed)
def email_requester_on_status(sender, ticket, actor, new_status, **kwargs):
    """Resolved/closed notices to the requester; behind NOTIFY_STATUS_EMAILS
    so installs that consider status internal can stay quiet."""
    if not settings.NOTIFY_STATUS_EMAILS or new_status not in ("resolved", "closed"):
        return
    if ticket.merged_into_id:  # Their request goes on in the other ticket.
        return
    if _is_staff(actor) and not _is_requester(ticket, actor):
        rate = new_status == "resolved" and feature_enabled("csat")
        context = {"rating_links": rating_links(ticket) if rate else []}
        send_event_email(new_status, ticket, recipient_for(ticket), context)


@receiver(ticket_replied)
def email_on_reply(sender, ticket, author, message, kind, **kwargs):
    """A staff reply is mailed to the requester; a customer's reply is
    announced to the assignees. Nobody is mailed their own message, and notes
    and system events never get here."""
    if author is None or kind != "reply":
        return
    if not _is_staff(author):
        email_assignees(ticket, author)
    elif not _is_requester(ticket, author):
        send_ticket_reply(message)
