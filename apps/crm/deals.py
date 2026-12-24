"""Moving deals through the pipeline, and what the open ones are likely to bring."""

from collections import defaultdict
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .models import CompanyProfile, Deal, DealEvent, Stage
from .numbers import cents

MONTHS = 6


@transaction.atomic
def start(deal, actor):
    """Save a new deal in the stage it has."""
    deal.created_by = actor
    deal.save()
    DealEvent.objects.create(deal=deal, actor=actor, to_stage=deal.stage.name)


@transaction.atomic
def move(deal, stage, actor, lost_reason=""):
    """Put *deal* in *stage*. A lost one needs a reason. Returns the deal."""
    # Two people dragging one card must not each write a move from the same stage.
    deal = Deal.objects.select_for_update().get(pk=deal.pk)
    lost_reason = lost_reason.strip()
    if stage.pipeline_id != deal.stage.pipeline_id:
        raise ValidationError({"stage": "Choose a stage of the deal's own pipeline."})
    if stage.kind == Stage.LOST and not lost_reason:
        raise ValidationError({"lost_reason": "Say why it was lost."})
    if stage == deal.stage and lost_reason == deal.lost_reason:
        return deal
    if stage != deal.stage:
        DealEvent.objects.create(
            deal=deal, actor=actor, from_stage=deal.stage.name, to_stage=stage.name
        )
        deal.stage = stage
        deal.closed_at = None if stage.kind == Stage.OPEN else timezone.now()
    deal.lost_reason = lost_reason if stage.kind == Stage.LOST else ""
    deal.save(update_fields=["stage", "closed_at", "lost_reason", "updated_at"])
    if stage.kind == Stage.WON:
        company = CompanyProfile.objects.filter(organization=deal.organization_id)
        company.exclude(status="client").update(status="client", updated_at=timezone.now())
    return deal


def forecast(deals, today):
    """What open *deals* should bring, each amount times its chance of winning.

    One row per month from this one on, then what falls outside them, then the
    total of the rows above it."""
    # month (or "late", "later", "none") -> [deals, one-time amount, monthly amount]
    sums = defaultdict(lambda: [0, Decimal(0), Decimal(0)])
    for deal in deals.filter(stage__kind=Stage.OPEN).select_related("stage"):
        row = sums[_bucket(deal.expected_close, today)]
        row[0] += 1
        row[1] += deal.amount_one_time * deal.stage.probability / 100
        row[2] += deal.amount_monthly * deal.stage.probability / 100
    first = today.year * 12 + today.month - 1
    months = [
        today.replace(year=n // 12, month=n % 12 + 1, day=1) for n in range(first, first + MONTHS)
    ]
    rows = [_row(month, sums[month]) for month in months]
    for bucket, label in (
        ("late", "Should have closed by now"),
        ("later", "Later"),
        ("none", "No date"),
    ):
        if bucket in sums:
            rows.append(_row(label, sums[bucket]))
    total = [sum(row[key] for row in rows) for key in ("deals", "one_time", "monthly")]
    return rows, _row("Total", total)


def _row(label, values):
    count, one_time, monthly = values
    # A month is a date, for the page to write out; anything else is its name.
    name = {"label": label} if isinstance(label, str) else {"month": label}
    return {**name, "deals": count, "one_time": cents(one_time), "monthly": cents(monthly)}


def _bucket(day, today):
    if day is None:
        return "none"
    if day < today:
        return "late"
    ahead = (day.year - today.year) * 12 + day.month - today.month
    return day.replace(day=1) if ahead < MONTHS else "later"
