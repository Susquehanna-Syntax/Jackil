from django.db.models import Q

from apps.tenancy.access import staff_of

from .models import Notification


def notify(recipients, verb, actor=None, ticket=None, organization=None, link=""):
    """Create notifications, skipping self-notifications and missing recipients.

    ``recipients`` is one user or any iterable of users; returns the rows made.
    """
    if recipients is None:  # e.g. the requester's account was deleted
        return []
    if getattr(recipients, "pk", None) is not None:
        recipients = [recipients]
    created = []
    for recipient in recipients:
        if recipient is None:
            continue
        if actor is not None and actor.pk == recipient.pk:
            continue
        created.append(
            Notification.objects.create(
                recipient=recipient,
                actor=actor,
                verb=verb[:255],
                ticket=ticket,
                organization=organization,
                link=link,
            )
        )
    return created


def notify_ticket_participants(ticket, verb, actor=None, exclude=None):
    """Notify the requester, assignees and watchers (minus actor/exclude)."""
    seen = set()
    exclude_ids = {u.pk for u in (exclude or []) if u}
    recipients = []
    if ticket.created_by_id:
        recipients.append(ticket.created_by)
    if ticket.assigned_to_id:
        recipients.append(ticket.assigned_to)
    recipients.extend(ticket.assigned_users.all())
    # Not somebody who has left the staff or the organization since.
    recipients.extend(ticket.watchers.filter(pk__in=staff_of(ticket.organization), is_active=True))
    for r in recipients:
        if r.pk in seen or r.pk in exclude_ids:
            continue
        seen.add(r.pk)
        notify(r, verb, actor=actor, ticket=ticket)


def visible_notes(request):
    """The person's notifications, without those of organizations they left."""
    return request.user.notifications.filter(
        Q(ticket=None) | Q(ticket__organization__in=request.organizations),
        Q(organization=None) | Q(organization__in=request.organizations),
    )
