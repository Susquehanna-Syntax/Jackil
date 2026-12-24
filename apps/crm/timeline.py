"""Everything that happened with a company, newest first.

Every source answers with rows of its own and the field that says when.
"""

from dataclasses import dataclass

from django.db.models import QuerySet

from apps.tickets.models import Ticket

from .models import Activity, Contract, DealEvent, Invoice, Payment, Quote


@dataclass(frozen=True)
class Source:
    kind: str
    template: str
    rows: QuerySet
    at: str


def _activities(organization):
    rows = Activity.objects.for_org(organization).exclude(done_at=None)
    rows = rows.select_related("contact", "created_by", "owner")
    return Source("activity", "crm/timeline/activity.html", rows, "done_at")


def _tickets(organization):
    return Ticket.objects.for_org(organization).select_related("organization")


def _resolved(organization):
    rows = _tickets(organization).exclude(closed_at=None)
    return Source("resolved", "crm/timeline/ticket.html", rows, "closed_at")


def _opened(organization):
    return Source("opened", "crm/timeline/ticket.html", _tickets(organization), "created_at")


def _moves(organization):
    rows = DealEvent.objects.for_org(organization).select_related("deal", "actor")
    return Source("deal", "crm/timeline/deal.html", rows, "created_at")


def _quotes(organization):
    rows = Quote.objects.for_org(organization).exclude(sent_at=None).defer("pdf")
    return Source("quote", "crm/timeline/quote.html", rows, "sent_at")


def _contracts(organization):
    rows = Contract.objects.for_org(organization).exclude(activated_at=None)
    return Source("contract", "crm/timeline/contract.html", rows, "activated_at")


def _invoices(organization):
    rows = Invoice.objects.for_org(organization).exclude(sent_at=None).defer("pdf")
    return Source("invoice", "crm/timeline/invoice.html", rows, "sent_at")


def _payments(organization):
    rows = Payment.objects.filter(invoice__organization=organization, credit=None)
    return Source(
        "payment", "crm/timeline/payment.html", rows.select_related("invoice"), "created_at"
    )


SOURCES = [_activities, _moves, _quotes, _contracts, _invoices, _payments, _resolved, _opened]


class Timeline:
    """Can be counted and sliced, which is all a Paginator asks for."""

    def __init__(self, organization):
        self.sources = [source(organization) for source in SOURCES]

    def count(self):
        return sum(source.rows.count() for source in self.sources)

    def __getitem__(self, part):
        # The newest n of everything are among the newest n of each source.
        entries = [
            {
                "kind": source.kind,
                "template": source.template,
                "at": getattr(row, source.at),
                "row": row,
            }
            for source in self.sources
            for row in source.rows.order_by(f"-{source.at}", "-pk")[: part.stop]
        ]
        entries.sort(key=lambda entry: entry["at"], reverse=True)
        return entries[part]
