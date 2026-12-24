from django.dispatch import receiver

from .approvals import stop_waiting
from .events import ticket_created, ticket_priority_changed, ticket_status_changed
from .services import record_event


@receiver(ticket_created)
def record_created(sender, ticket, **kwargs):
    record_event(ticket, None, "created", "status", "", ticket.status)


@receiver(ticket_status_changed)
def record_status_changed(
    sender, ticket, actor, new_status, old_status=None, automated=False, **kwargs
):
    # change_status_and_priority sends this only for a real change, after the save.
    if automated:
        record_event(ticket, None, "automation", "status", old_status, new_status)
    else:
        record_event(ticket, actor, "status", "status", old_status, new_status)
    if old_status == "awaiting_approval":
        stop_waiting(ticket, actor)


@receiver(ticket_priority_changed)
def record_priority_changed(
    sender, ticket, actor, old_priority, new_priority, automated=False, **kwargs
):
    if automated:
        record_event(ticket, None, "automation", "priority", old_priority, new_priority)
    else:
        record_event(ticket, actor, "priority", "priority", old_priority, new_priority)
