"""Lists of email addresses, kept as "a@x.example, b@x.example" (issue #44)."""

from django.core.exceptions import ValidationError
from django.core.validators import validate_email

MAX_ADDRESSES = 20


def split_addresses(text):
    """The addresses in *text*, lower-cased, each once."""
    return list(dict.fromkeys(part.strip().lower() for part in text.split(",") if part.strip()))


def join_addresses(addresses):
    return ", ".join(addresses)


def clean_addresses(text):
    """split_addresses, or ValidationError when one is wrong or there are too many."""
    addresses = split_addresses(text)
    if len(addresses) > MAX_ADDRESSES:
        raise ValidationError(f"At most {MAX_ADDRESSES} addresses.")
    for address in addresses:
        try:
            validate_email(address)
        except ValidationError:
            raise ValidationError(f"“{address}” is not an email address.") from None
    return addresses


def copied_only(ticket):
    """Whom the customer's emails also went to, but who isn't on the ticket's CC."""
    lists = (
        ticket.messages.filter(kind="incoming_email").exclude(cc="").values_list("cc", flat=True)
    )
    known = split_addresses(ticket.cc)
    copied = split_addresses(",".join(lists.order_by("created_at")))
    return [address for address in copied if address not in known][:MAX_ADDRESSES]


def is_address(text):
    try:
        validate_email(text)
    except ValidationError:
        return False
    return True
