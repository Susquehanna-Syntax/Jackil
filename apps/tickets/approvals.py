"""Asking people to approve a ticket before work on it starts (issue #53).

A ticket waits in ``awaiting_approval``, with its SLA clock paused, until the
people asked have answered. It is ``open`` again after that, whatever they
said: what to do about a refusal is for the agent on the ticket.
"""

from django.db import transaction
from django.utils import timezone

from apps.tenancy.access import approvers_of

from .models import Approval, Ticket
from .services import CLOSED_STATUSES, change_status_and_priority, record_system_event

DECISIONS = ("approved", "rejected")


class CannotDecide(Exception):
    """This person cannot answer, or no longer; the message says why."""


def _name(person):
    return person.get_full_name() or person.username


def _names(people):
    return ", ".join(_name(person) for person in people)


def _lock(ticket):
    """Requests and answers for one ticket take turns. The instance the caller
    holds may be older than the last of them."""
    Ticket.objects.select_for_update().filter(pk=ticket.pk).order_by().values_list("pk").first()
    ticket.refresh_from_db(
        fields=["status", "closed_at", "status_changed_at", "approval_mode", "created_by"]
    )


def possible_approvers(ticket):
    """Who can be asked: the organization's staff and the customers chosen for
    it, except the requester, since nobody approves their own request."""
    people = approvers_of(ticket.organization)
    if ticket.created_by_id:
        people = people.exclude(pk=ticket.created_by_id)
    return people.order_by("username")


def request_approval(ticket, approvers, actor, mode="any"):
    """Ask *approvers* and put the ticket on hold. Returns who was asked.

    Asked while others are still deciding, they join them; a request that wants
    everybody's approval stays one. Finished tickets are left alone.
    """
    from apps.notifications.email import email_approval
    from apps.notifications.service import notify

    if mode not in dict(Ticket.APPROVAL_MODES):
        raise ValueError(f"Invalid approval mode: {mode}")
    wanted = {person.pk for person in approvers}
    with transaction.atomic():
        _lock(ticket)
        if not wanted or ticket.status in CLOSED_STATUSES:
            return []
        waiting = ticket.status == "awaiting_approval"
        people = possible_approvers(ticket).filter(pk__in=wanted)
        if waiting:
            people = people.exclude(
                approvals__in=ticket.approvals.filter(status__in=("pending", "approved"))
            )
        people = list(people)
        if not people:
            if not waiting:
                record_system_event(
                    ticket, actor, "Approval is needed, but nobody was found who can give it"
                )
            return []
        if not waiting or mode == "all":
            ticket.approval_mode = mode
        for person in people:
            Approval.objects.update_or_create(
                ticket=ticket,
                approver=person,
                defaults={"status": "pending", "decided_at": None, "comment": ""},
            )
        record_system_event(ticket, actor, f"Approval requested from {_names(people)}")
        # Saves approval_mode as well.
        change_status_and_priority(ticket, actor, status="awaiting_approval")
        notify(people, f'Your approval is needed: "{ticket.title}"', actor=actor, ticket=ticket)
        email_approval(ticket, people, actor)
    return people


def approval_for(ticket, user):
    """The answer the ticket waits for from *user*, if they may give one."""
    if ticket.status != "awaiting_approval" or ticket.created_by_id == user.pk:
        return None
    waiting = ticket.approvals.filter(approver=user, status="pending")
    # They may have left the staff or the organization since they were asked.
    return waiting.filter(approver__in=approvers_of(ticket.organization)).first()


def tickets_to_approve(user, organization):
    """The tickets that wait for an answer of this customer."""
    if user.approves_in_id != organization.pk:
        return Ticket.objects.none()
    return (
        Ticket.objects.for_org(organization)
        .filter(status="awaiting_approval", approvals__approver=user, approvals__status="pending")
        .exclude(created_by=user)
        .order_by("created_at")
    )


def decide(approval, actor, decision, comment=""):
    """Record the answer of the person who was asked, and nobody else's."""
    from apps.notifications.service import notify_ticket_participants

    if decision not in DECISIONS:
        raise ValueError(f"Invalid decision: {decision}")
    with transaction.atomic():
        ticket = approval.ticket
        _lock(ticket)
        # Read again under the lock: another answer may have settled it.
        current = approval_for(ticket, actor)
        if current is None or current.pk != approval.pk:
            raise CannotDecide("This approval is not waiting for you.")
        current.status = decision
        current.decided_at = timezone.now()
        current.comment = comment.strip()
        current.save()
        said = "Approved" if decision == "approved" else "Rejected"
        why = f": {current.comment}" if current.comment else ""
        record_system_event(ticket, actor, f"{said} by {_name(actor)}{why}")

        waiting = ticket.approvals.filter(status="pending")
        if decision == "approved" and ticket.approval_mode == "all" and waiting.exists():
            return current
        waiting.update(status="cancelled")
        change_status_and_priority(ticket, actor, status="open")
        notify_ticket_participants(ticket, f'{said}: "{ticket.title}"', actor=actor)
    return current


def stop_waiting(ticket, actor):
    """The ticket was moved on without the approvals it still waited for."""
    waiting = ticket.approvals.filter(status="pending").select_related("approver")
    names = _names(row.approver for row in waiting if row.approver)
    if waiting.update(status="cancelled"):
        record_system_event(
            ticket, actor, f"Moved on without the approval of {names or 'a deleted user'}"
        )
