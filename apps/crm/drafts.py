"""Putting what is to be billed on a draft invoice.

A contract is billed on its day of every month: the fee and services of that month
before it, and the hours beyond the agreed ones of the month before after it.
Time that no contract covers and the one-time lines of accepted quotes go along.
Everything that was put on a draft is marked, so running this again adds nothing.
"""

import logging
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone

from apps.licensing import service as licensing
from apps.tenancy.access import staff_of
from apps.tenancy.models import Organization
from apps.timetracking.reports import entries_between

from .contracts import entries, month_of, next_month, usage
from .invoices import create
from .models import (
    BilledTime,
    CompanyProfile,
    Contract,
    ContractMonth,
    ContractUsage,
    CrmSettings,
    InvoiceLine,
    Quote,
    QuoteLine,
    TaxRate,
)
from .notices import tell
from .numbers import cents

logger = logging.getLogger("jackil.crm")

#: Time is billed by ticket, until that makes too many lines to read.
MAX_TIME_LINES = 60
#: Time that is written down late is still looked for this long.
LATE = timedelta(days=366)
ONE_TIME = ("description", "quantity", "unit_price", "discount", "tax_rate")


class Draft:
    """The lines of one invoice to be, and what to mark once they are saved."""

    def __init__(self, organization, today):
        self.organization, self.today = organization, today
        self.tax = TaxRate.default_percent()
        self.lines, self.months, self.time = [], [], []

    def add(self, description, quantity, price, **data):
        data = {"tax_rate": self.tax} | data
        line = InvoiceLine(
            description=description, quantity=Decimal(quantity), unit_price=price, **data
        )
        self.lines.append(line)
        return line

    def add_contracts(self):
        """Every month of every contract that is due and not billed."""
        contracts = Contract.objects.for_org(self.organization).exclude(activated_at=None)
        for contract in contracts.order_by("pk"):
            for month in months_due(contract, self.today):
                self._fees(contract, month)
                self._hours(contract, month)
                self.months.append(ContractMonth(contract=contract, month=month))

    def _fees(self, contract, month):
        if contract.end and month > month_of(contract.end):
            return  # over: only its last hours are left to bill
        when, about = f"{month:%B %Y}", {"contract": contract}
        if contract.monthly_fee:
            self.add(f"{contract.title}, {when}", 1, contract.monthly_fee, **about)
        if contract.kind == Contract.BLOCK and month == month_of(contract.start):
            self.add(
                f"{contract.title}: block of hours",
                contract.block_hours,
                contract.hourly_rate,
                **about,
            )
        for line in contract.lines.all():
            data = {name: getattr(line, name) for name in ("discount", "tax_rate")} | about
            self.add(f"{line.description}, {when}", line.quantity, line.unit_price, **data)

    def _hours(self, contract, month):
        """Close the month before, and look again at those that were closed."""
        before = month_of(month - timedelta(days=1))
        if not contract.counts_hours or before < _first_month(contract):
            return
        until = month - timedelta(days=1)
        if contract.kind == Contract.BLOCK:
            row, _ = ContractUsage.objects.get_or_create(
                contract=contract, month=month_of(contract.start), defaults={"included": 0}
            )
            # A block that was made larger has more in it from the start.
            row.included = contract.block_hours * 60
            self._extra(contract, row, contract.start, until, "in all")
            return
        ContractUsage.objects.get_or_create(
            contract=contract,
            month=before,
            defaults={"included": usage(contract, until).total},
        )
        for row in contract.usages.filter(month__gte=month - LATE).order_by("month"):
            last = next_month(row.month) - timedelta(days=1)
            self._extra(contract, row, row.month, last, f"in {row.month:%B %Y}")

    def _extra(self, contract, row, start, end, when):
        time = entries(contract, start, end)
        row.used = time.aggregate(sum=Sum("minutes"))["sum"] or 0
        over = max(row.used - row.included, Decimal(0))
        more = hours(over) - hours(row.over)
        if more > 0:
            self.add(
                f"{contract.title}: hours beyond the contract {when}",
                more,
                contract.hourly_rate,
                contract=contract,
            )
            row.over = over
        row.save()
        BilledTime.objects.bulk_create(
            BilledTime(entry=entry, contract=contract) for entry in time.filter(crm_billed=None)
        )

    def add_quotes(self):
        rows = QuoteLine.objects.filter(
            quote__organization=self.organization,
            quote__status=Quote.ACCEPTED,
            recurring=False,
            invoiced=None,
        )
        for row in rows.select_related("quote").order_by("quote", "order", "pk"):
            data = {name: getattr(row, name) for name in ONE_TIME}
            self.lines.append(InvoiceLine(quote_line=row, **data))

    def add_time(self, until):
        """Time up to and with *until* that no contract covers."""
        since = CrmSettings.get_solo().bill_time_from
        time = entries_between(since, until, [self.organization.pk])
        time = time.filter(billable=True, crm_billed=None)
        for start, end in _covered(self.organization):
            covered = Q(entry_date__gte=start)
            if end:
                covered &= Q(entry_date__lte=end)
            time = time.exclude(covered)
        rate = CompanyProfile.of(self.organization).hourly_rate or Decimal(0)
        groups = defaultdict(list)
        for entry in time:
            price = rate if entry.hourly_rate is None else entry.hourly_rate
            groups[entry.ticket, price].append(entry)
        if len(groups) > MAX_TIME_LINES:
            merged = defaultdict(list)
            for (_, price), found in groups.items():
                merged[None, price] += found
            groups = merged
        for (ticket, price), found in groups.items():
            about = f"{ticket.display_key} {ticket.title}" if ticket else "Work by the hour"
            line = self.add(about, hours(sum(entry.minutes for entry in found)), price)
            self.time.append((line, found))


def hours(minutes):
    return cents(Decimal(minutes) / 60)


def _covered(organization):
    """When time was paid for in another way: hours of a contract, or a fixed fee."""
    kinds = (*Contract.HOURS, Contract.FIXED)
    contracts = Contract.objects.for_org(organization).filter(kind__in=kinds)
    return contracts.exclude(activated_at=None).values_list("start", "end")


def _first_month(contract):
    """Nothing from before it was started here: that was billed elsewhere."""
    return month_of(max(contract.start, timezone.localdate(contract.activated_at)))


def months_due(contract, today):
    """The months of *contract* to be billed by now. One more than it lasted, for
    the hours of its last month."""
    if contract.end and contract.end < contract.start:
        return []  # cancelled before it began
    done = {row.month for row in contract.billed_months.all()}
    last = month_of(today)
    if contract.end:
        last = min(last, next_month(contract.end))
    due, month = [], _first_month(contract)
    while month <= last:
        if (
            month not in done
            and max(contract.start, month.replace(day=contract.billing_day)) <= today
        ):
            due.append(month)
        month = next_month(month)
    return due


@transaction.atomic
def draft_for(organization, user=None):
    """A draft with everything that is to be billed to *organization* by now.
    None when there is nothing. Without a *user* it is the monthly run: it only
    starts for a contract that is due, and leaves today's time alone."""
    # One at a time, or both would find the same time.
    Organization.objects.select_for_update().get(pk=organization.pk)
    today = timezone.localdate()
    draft = Draft(organization, today)
    draft.add_contracts()
    if user is None and not draft.months:
        return None
    draft.add_quotes()
    draft.add_time(today if user else today - timedelta(days=1))
    invoice = create(organization, draft.lines, user) if draft.lines else None
    for row in draft.months:
        row.invoice = invoice
    ContractMonth.objects.bulk_create(draft.months)
    BilledTime.objects.bulk_create(
        BilledTime(entry=entry, line=line) for line, found in draft.time for entry in found
    )
    return invoice


def run():
    """Draft what is due today, for every company with a contract."""
    if not licensing.has_feature("crm"):
        return 0
    today, made = timezone.localdate(), 0
    contracts = Contract.objects.exclude(activated_at=None).prefetch_related("billed_months")
    due = {c.organization_id for c in contracts if months_due(c, today)}
    for organization in Organization.objects.filter(pk__in=due):
        try:
            with transaction.atomic():
                invoice = draft_for(organization)
                if invoice:
                    _tell(invoice)
                    made += 1
        except Exception:
            # The others still want their invoices.
            logger.exception("invoice for organization %s could not be drafted", organization.pk)
    return made


def _tell(invoice):
    company = invoice.organization
    owner = CompanyProfile.of(company).account_owner_id
    text = f"An invoice for {company.name} is ready to be checked and sent"
    page = ("crm:invoice_detail", {"pk": invoice.pk})
    for person in staff_of(company).filter(Q(role="admin") | Q(pk=owner), is_active=True):
        tell(person, text, "invoice", company, page, {"text": text, "invoice": invoice})
