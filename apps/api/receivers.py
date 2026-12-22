"""What happens to tickets, passed on to webhooks."""

from django.dispatch import receiver

from apps.tickets.events import (
    sla_breached,
    ticket_created,
    ticket_priority_changed,
    ticket_rated,
    ticket_replied,
    ticket_status_changed,
)

from .webhooks import enqueue_webhooks


@receiver(ticket_created)
def on_ticket_created(sender, ticket, **kwargs):
    enqueue_webhooks("ticket.created", ticket)


@receiver(ticket_replied)
def on_ticket_replied(sender, ticket, message, author, **kwargs):
    # Not the text: a receiver that needs it can read it with an API key.
    reply = {"id": message.pk, "kind": message.kind, "author": author.username if author else ""}
    enqueue_webhooks("ticket.replied", ticket, message=reply)


@receiver(ticket_status_changed)
def on_ticket_status_changed(sender, ticket, old_status=None, new_status=None, **kwargs):
    change = {"from": old_status, "to": new_status}
    enqueue_webhooks("ticket.status_changed", ticket, change=change)
    enqueue_webhooks("ticket.updated", ticket)


@receiver(ticket_priority_changed)
def on_ticket_priority_changed(sender, ticket, old_priority, new_priority, **kwargs):
    change = {"from": old_priority, "to": new_priority}
    enqueue_webhooks("ticket.priority_changed", ticket, change=change)


@receiver(sla_breached)
def on_sla_breached(sender, ticket, kinds, **kwargs):
    enqueue_webhooks("sla.breached", ticket, targets=list(kinds))


@receiver(ticket_rated)
def on_ticket_rated(sender, ticket, rating, **kwargs):
    details = {"score": rating.score, "comment": rating.comment}
    enqueue_webhooks("ticket.rated", ticket, rating=details)
