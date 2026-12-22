"""Parent and child tickets (issue #52)."""

from django.db import transaction

from .models import Ticket
from .services import CLOSED_STATUSES, change_status_and_priority, record_system_event


class NotAParent(Exception):
    """The ticket cannot have this parent; the message says why."""


def check_parent(ticket, parent):
    """Raise NotAParent if *parent* cannot be the parent of *ticket*."""
    if parent.organization_id != ticket.organization_id:
        raise NotAParent("The parent has to be a ticket of the same organization.")
    if parent.merged_into_id:
        raise NotAParent(f"{parent.display_key} was merged into another ticket.")
    seen, above = set(), parent.pk
    while above and above not in seen:
        if above == ticket.pk:
            raise NotAParent("A ticket cannot be its own parent, directly or through others.")
        seen.add(above)
        above = Ticket.objects.filter(pk=above).values_list("parent", flat=True).first()


def set_parent(ticket, parent, actor):
    """Put *ticket* under *parent*, or under none. Notes it on both."""
    with transaction.atomic():
        rows = Ticket.objects.filter(pk__in={ticket.pk, getattr(parent, "pk", None)} - {None})
        # In one order, so two people linking the same pair wait for each other.
        list(rows.order_by("pk").select_for_update())
        ticket.refresh_from_db(fields=["parent"])
        before = ticket.parent
        if before == parent:
            return
        if parent is not None:
            check_parent(ticket, parent)
        ticket.parent = parent
        ticket.save(update_fields=["parent", "updated_at"])
        if before is not None:
            record_system_event(ticket, actor, f"No longer a child of {before.display_key}")
            record_system_event(before, actor, f"{ticket.display_key} is no longer a child")
        if parent is not None:
            record_system_event(ticket, actor, f"Made a child of {parent.display_key}")
            record_system_event(parent, actor, f"{ticket.display_key} was added as a child")


def open_children(ticket):
    return list(ticket.children.exclude(status__in=CLOSED_STATUSES).order_by("pk"))


def close_children(ticket, actor):
    """Give the open tickets under *ticket* its status."""
    for child in open_children(ticket):
        record_system_event(child, actor, f"Finished together with {ticket.display_key}")
        change_status_and_priority(child, actor, status=ticket.status)
        close_children(child, actor)
