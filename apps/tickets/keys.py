"""Allocation of readable ticket keys (TKT-n), separate from the pk."""

from django.db import transaction

from .models import TicketKeyCounter


def next_ticket_key(organization):
    """Reserve and return the next key of *organization*, under its own prefix."""
    prefix = organization.ticket_key_prefix
    with transaction.atomic():
        counter, _ = TicketKeyCounter.objects.select_for_update().get_or_create(
            organization=organization, prefix=prefix
        )
        number = counter.next_number
        counter.next_number = number + 1
        counter.save(update_fields=["next_number"])
    return f"{prefix}-{number}"
