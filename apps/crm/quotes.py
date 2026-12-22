"""Writing, sending and revising quotes."""

from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import CrmSettings, Quote, QuoteLine
from .numbers import take
from .pdf import quote_pdf

#: What a new version or a copy takes over.
CONTENT = (
    "organization",
    "title",
    "contact",
    "deal",
    "intro",
    "terms",
    "valid_until",
    "starts_project",
)
LINE = (
    "catalog_item",
    "description",
    "quantity",
    "unit_price",
    "discount",
    "tax_rate",
    "recurring",
)


def totals(lines):
    """The four sums of a quote. Each line is rounded on its own, then added up,
    so the page, the PDF and the invoice can never differ by a cent."""
    sums = dict.fromkeys(
        ("subtotal_one_time", "tax_one_time", "subtotal_monthly", "tax_monthly"), Decimal(0)
    )
    for line in lines:
        when = "monthly" if line.recurring else "one_time"
        sums[f"subtotal_{when}"] += line.net
        sums[f"tax_{when}"] += line.tax
    return sums


def locked(quote, *statuses):
    """The quote as it is now, if it is still in one of *statuses*."""
    fresh = Quote.objects.select_for_update().get(pk=quote.pk)
    if fresh.status not in statuses:
        raise ValidationError(f"This quote is {fresh.get_status_display().lower()} already.")
    return fresh


@transaction.atomic
def save(quote, lines, user):
    """Save a draft with *lines* in place of those it had."""
    if quote.pk is None:
        year = timezone.localdate().year
        quote.number = f"Q-{year}-{take(f'quote-{year}'):04d}"
        quote.created_by = user
    else:
        locked(quote, Quote.DRAFT)
        quote.lines.all().delete()
    _write(quote, lines)
    return quote


def _write(quote, lines):
    for name, amount in totals(lines).items():
        setattr(quote, name, amount)
    quote.save()
    for order, line in enumerate(lines):
        line.quote, line.order = quote, order
    QuoteLine.objects.bulk_create(lines)


@transaction.atomic
def mark_sent(quote):
    """From here on it stays as it is, and so does its PDF."""
    quote = locked(quote, Quote.DRAFT)
    if not quote.lines.exists():
        raise ValidationError("Add at least one line first.")
    if quote.valid_until < timezone.localdate():
        raise ValidationError("The date it is valid until has passed.")
    quote.status, quote.sent_at = Quote.SENT, timezone.now()
    quote.pdf = quote_pdf(quote)
    quote.save()
    return quote


def replaced_by(quote):
    """The newest version, when *quote* is not that."""
    newer = Quote.objects.filter(number=quote.number, version__gt=quote.version)
    return newer.order_by("-version").first()


@transaction.atomic
def revise(quote, user):
    """The next version of a quote that was sent, as a draft."""
    quote = locked(quote, Quote.SENT, Quote.DECLINED, Quote.EXPIRED)
    if replaced_by(quote):
        raise ValidationError("There is a newer version of this quote already.")
    return _copy(quote, user, number=quote.number, version=quote.version + 1)


@transaction.atomic
def duplicate(quote, user):
    """The same offer again as a quote of its own."""
    return _copy(quote, user)


def _copy(quote, user, **identity):
    copy = Quote(**{name: getattr(quote, name) for name in CONTENT}, **identity, created_by=user)
    valid = timezone.localdate() + timedelta(days=CrmSettings.get_solo().quote_valid_days)
    copy.valid_until = max(copy.valid_until, valid)
    # Only an admin starts projects, so only their own copy still does.
    copy.starts_project = copy.starts_project and user.role == "admin"
    lines = [
        QuoteLine(**{name: getattr(line, name) for name in LINE})
        for line in quote.lines.select_related("catalog_item")
    ]
    if copy.number:
        _write(copy, lines)
        return copy
    return save(copy, lines, user)


def expire():
    """Quotes nobody answered in time. Returns how many."""
    late = Quote.objects.filter(status=Quote.SENT, valid_until__lt=timezone.localdate())
    return late.update(status=Quote.EXPIRED, updated_at=timezone.now())
