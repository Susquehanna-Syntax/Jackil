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


def is_address(text):
    try:
        validate_email(text)
    except ValidationError:
        return False
    return True
