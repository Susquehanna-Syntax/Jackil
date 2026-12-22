"""Contracts: starting and ending them, and the hours used of them.

Hours are never stored: they are the billable time on the company's tickets, so
they change when the time does. At most one contract with hours covers a company
on any day, or an hour would count twice.
"""

import logging
from calendar import monthrange
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q, Sum
from django.db.models.functions import TruncMonth
from django.utils import timezone

from apps.licensing import service as licensing
from apps.tenancy.access import staff_of
from apps.tenancy.models import Organization
from apps.timetracking.reports import entries_between

from .models import CompanyProfile, Contract, ContractAlert, ContractLine
from .notices import tell
from .numbers import take

logger = logging.getLogger("jackil.crm")

THRESHOLDS = (100, 90, 75)
#: Staff are told this long before the last day to give notice.
NOTICE = timedelta(days=30)


@dataclass(frozen=True)
class Usage:
    """Minutes used of a contract in one period: a month, or all of a block."""

    start: date
    end: date
    used: int
    included: Decimal
    carried: Decimal = Decimal(0)

    @property
    def total(self):
        return self.included + self.carried

    @property
    def left(self):
        return max(self.total - self.used, Decimal(0))

    @property
    def over(self):
        return max(self.used - self.total, Decimal(0))

    @property
    def percent(self):
        """Rounded down: 100 means that everything is used."""
        if not self.total:
            return 100 if self.used else 0
        return int(self.used * 100 / self.total)


def month_of(day):
    return day.replace(day=1)


def next_month(day):
    return month_of(day) + timedelta(days=monthrange(day.year, day.month)[1])


def entries(contract, start, end):
    """The time that counts against it from *start* to *end*."""
    start = max(start, contract.start)
    end = min(end, contract.end or end)
    rows = entries_between(start, end, [contract.organization_id]).filter(billable=True)
    # Not what was billed on its own, before there was a contract.
    return rows.filter(Q(crm_billed=None) | Q(crm_billed__contract=contract))


def usage(contract, on=None):
    """What was used by *contract* in the period *on* is in, or None when it is
    not about hours. A day outside the contract means its first or last period."""
    if not contract.counts_hours:
        return None
    on = max(on or timezone.localdate(), contract.start)
    on = min(on, contract.end or on)
    if contract.kind == Contract.BLOCK:
        last = contract.end or max(on, timezone.localdate())
        used = entries(contract, contract.start, last).aggregate(sum=Sum("minutes"))["sum"]
        return Usage(contract.start, last, used or 0, contract.block_hours * 60)
    return _month(contract, on)


def _month(contract, on):
    wanted, included = month_of(on), contract.included_hours * 60
    until = next_month(on) - timedelta(days=1)
    # Without carrying over, the months before do not matter.
    since = contract.start if contract.rollover_unused else wanted
    rows = entries(contract, since, until).order_by().annotate(month=TruncMonth("entry_date"))
    used = defaultdict(int)
    for month, minutes in rows.values_list("month").annotate(Sum("minutes")):
        used[month] = minutes
    month, carried = month_of(max(since, contract.start)), Decimal(0)
    while month < wanted:
        # What came from the month before goes first, and what is left of that is gone.
        own = max(used[month] - carried, 0)
        carried = max(included - own, Decimal(0))
        month = next_month(month)
    start = max(wanted, contract.start)
    return Usage(start, min(until, contract.end or until), used[wanted], included, carried)


def _last_day(contract):
    """The last day it covers, as far as anybody knows now."""
    renews = contract.status in (Contract.DRAFT, Contract.ACTIVE) and contract.renews_for
    return date.max if renews or contract.end is None else contract.end


def _refuse_overlap(contract):
    """Call it with the company locked."""
    if not contract.counts_hours:
        return
    others = Contract.objects.for_org(contract.organization).filter(kind__in=Contract.HOURS)
    for other in others.exclude(pk=contract.pk).exclude(activated_at=None):
        first = max(other.start, contract.start)
        if first <= min(_last_day(other), _last_day(contract)):
            until = _last_day(other)
            when = "from then on" if until == date.max else f"until {until:%d %b %Y}"
            raise ValidationError(
                f"{other.number} covers this company's hours from {other.start:%d %b %Y} {when}. "
                "One contract with hours can run at a time."
            )


def _locked(contract, *statuses):
    # The company first: two of its contracts are compared with each other.
    Organization.objects.select_for_update().get(pk=contract.organization_id)
    fresh = Contract.objects.select_for_update().get(pk=contract.pk)
    if fresh.status not in statuses:
        raise ValidationError(f"This contract is {fresh.get_status_display().lower()} already.")
    return fresh


@transaction.atomic
def save(contract, lines, user):
    """Save a draft or an active contract with *lines* in place of those it had."""
    if contract.pk is None:
        contract.number = f"C-{take('contract'):04d}"
        contract.created_by = user
    else:
        fresh = _locked(contract, Contract.DRAFT, Contract.ACTIVE)
        contract.status, contract.activated_at = fresh.status, fresh.activated_at
        if fresh.status == Contract.ACTIVE:
            contract.kind, contract.start = fresh.kind, fresh.start
            _refuse_overlap(contract)
        contract.lines.all().delete()
    contract.save()
    for order, line in enumerate(lines):
        line.contract, line.order = contract, order
    ContractLine.objects.bulk_create(lines)
    return contract


@transaction.atomic
def activate(contract):
    contract = _locked(contract, Contract.DRAFT)
    if contract.end and contract.end < timezone.localdate():
        raise ValidationError("Its last day has passed.")
    _refuse_overlap(contract)
    contract.status, contract.activated_at = Contract.ACTIVE, timezone.now()
    contract.save(update_fields=["status", "activated_at", "updated_at"])
    CompanyProfile.objects.filter(organization=contract.organization_id).exclude(
        status="client"
    ).update(status="client", updated_at=timezone.now())
    return contract


@transaction.atomic
def cancel(contract):
    """Today is its last day, unless that has been already."""
    contract = _locked(contract, Contract.DRAFT, Contract.ACTIVE)
    today = timezone.localdate()
    contract.status = Contract.CANCELLED
    contract.end = min(contract.end or today, today)
    contract.save(update_fields=["status", "end", "updated_at"])
    return contract


def renewed(contract):
    """Its last day after one more term."""
    first = contract.end + timedelta(days=1)
    years, month = divmod(first.month - 1 + contract.renews_for, 12)
    year, month = first.year + years, month + 1
    day = min(first.day, monthrange(year, month)[1])
    return date(year, month, day) - timedelta(days=1)


def review():
    """End or renew what has had its last day, and tell staff what they should
    know. Runs with the reminders. Returns how many notices were sent."""
    if not licensing.has_feature("crm"):
        return 0
    sent = 0
    for pk in list(Contract.objects.filter(status=Contract.ACTIVE).values_list("pk", flat=True)):
        try:
            sent += _review(pk)
        except Exception:
            # The others still have to be looked at.
            logger.exception("contract %s could not be reviewed", pk)
    return sent


@transaction.atomic
def _review(pk):
    contract = Contract.objects.select_for_update().select_related("organization").get(pk=pk)
    if contract.status != Contract.ACTIVE:
        return 0
    today = timezone.localdate()
    if contract.end and contract.end < today:
        while contract.renews_for and contract.end < today:
            contract.end = renewed(contract)
        if contract.end < today:
            contract.status = Contract.ENDED
        contract.save(update_fields=["status", "end", "updated_at"])
    if contract.status == Contract.ENDED or contract.start > today:
        return 0
    return _tell_hours(contract, today) + _tell_end(contract, today)


def _tell_hours(contract, today):
    now = usage(contract, today)
    if now is None:
        return 0
    period = contract.start if contract.kind == Contract.BLOCK else month_of(today)
    # The highest one says it all. Those below it are never news again.
    crossed = [percent for percent in THRESHOLDS if now.percent >= percent]
    new = [percent for percent in crossed if _first(contract, str(percent), period)]
    if not new or new[0] != crossed[0]:
        return 0
    what = "its block" if contract.kind == Contract.BLOCK else "this month"
    return _tell(contract, f"{now.percent}% of the hours of {what} are used", now)


def _tell_end(contract, today):
    if contract.end is None or today < contract.last_notice - NOTICE:
        return 0
    if not _first(contract, "end", contract.end):
        return 0
    text = f"{'renews after' if contract.renews_for else 'ends on'} {contract.end:%d %b %Y}"
    if contract.notice_days:
        text += f", with notice until {contract.last_notice:%d %b %Y}"
    return _tell(contract, text, None)


def _first(contract, kind, period):
    return ContractAlert.objects.get_or_create(contract=contract, kind=kind, period=period)[1]


def _tell(contract, what, now):
    company = contract.organization
    owner = CompanyProfile.of(company).account_owner_id
    people = staff_of(company).filter(Q(role="admin") | Q(pk=owner), is_active=True)
    text = f"{contract.number} {contract.title} ({company.name}): {what}"
    page = ("crm:contract_detail", {"pk": contract.pk})
    for person in people:
        tell(person, text, "contract", company, page, {"text": text, "usage": now})
    return len(people)
