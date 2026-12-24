"""Allocation of readable ticket keys (TKT-n), separate from the pk."""

from django.conf import settings
from django.db import transaction

from .models import TicketKeyCounter


def next_ticket_key(prefix=None):
    """Reserve and return the next key for *prefix* (default settings)."""
    if prefix is None:
        prefix = settings.TICKET_KEY_PREFIX
    with transaction.atomic():
        counter, _ = TicketKeyCounter.objects.select_for_update().get_or_create(prefix=prefix)
        number = counter.next_number
        counter.next_number = number + 1
        counter.save(update_fields=["next_number"])
    return f"{prefix}-{number}"
