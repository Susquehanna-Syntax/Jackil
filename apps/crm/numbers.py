"""Amounts to the cent, and document numbers without gaps."""

from decimal import ROUND_HALF_UP, Decimal

from django.apps import apps
from django.db import transaction


def cents(amount):
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@transaction.atomic
def take(name):
    """The next number of the sequence *name*.

    Call it in the transaction that saves the document. Its row stays locked until
    that ends, so nobody is given the same number, and one that is rolled back
    gives its number back."""
    sequences = apps.get_model("crm", "Sequence").objects
    sequences.get_or_create(name=name)
    row = sequences.select_for_update().get(name=name)
    row.last += 1
    row.save(update_fields=["last"])
    return row.last
