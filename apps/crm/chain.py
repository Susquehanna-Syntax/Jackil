"""How one piece of work went: the deal, its quote, the contract and the invoice.

Every item shows the whole chain, so the way back and the next step are one click."""

from dataclasses import dataclass

from django.urls import reverse

from .models import Contract, Deal, Invoice, Quote


@dataclass
class Step:
    label: str
    #: The deal, quote, contract or invoice. None when there is none yet.
    row: object = None
    url: str = ""
    #: Where one is made, when it follows from what is there.
    add: str = ""
    current: bool = False

    @property
    def text(self):
        return getattr(self.row, "title", "") or str(self.row)


def _invoice_of(company, quote, contract):
    """The newest invoice with something of *contract* or *quote* on it."""
    rows = Invoice.objects.for_org(company).defer("pdf")
    for found in (
        contract and rows.filter(lines__contract=contract),
        quote and rows.filter(lines__quote_line__quote=quote),
    ):
        if found and (invoice := found.order_by("-pk").first()):
            return invoice
    return None


def _source_of(invoice):
    """The quote and the contract an invoice bills. A credit note has those of the
    invoice it takes from."""
    lines = (invoice.credit_of or invoice).lines
    line = lines.exclude(contract=None).select_related("contract__quote__deal").first()
    if line:
        return line.contract.quote, line.contract
    line = lines.exclude(quote_line=None).select_related("quote_line__quote__deal").first()
    return (line.quote_line.quote if line else None), None


def _follow(item):
    """``(deal, quote, contract, invoice)`` that belong with *item*."""
    company = item.organization
    if isinstance(item, Invoice):
        quote, contract = _source_of(item)
        return quote and quote.deal, quote, contract, item
    if isinstance(item, Contract):
        quote, contract = item.quote, item
    else:
        if isinstance(item, Deal):
            theirs = Quote.objects.for_org(company).filter(deal=item).defer("pdf")
            # The one that was accepted, or else the newest.
            quote = theirs.filter(status=Quote.ACCEPTED).first() or theirs.first()
        else:
            quote = item
        contract = quote and Contract.objects.for_org(company).filter(quote=quote).first()
    deal = item if isinstance(item, Deal) else quote and quote.deal
    return deal, quote, contract, _invoice_of(company, quote, contract)


def chain(item):
    """The steps from deal to invoice, with *item* as the current one."""
    deal, quote, contract, invoice = _follow(item)
    slug = item.organization.slug
    steps = [
        Step("Deal", deal, "crm:deal_detail"),
        Step("Quote", quote, "crm:quote_detail"),
        Step("Contract", contract, "crm:contract_detail"),
        Step("Invoice", invoice, "crm:invoice_detail"),
    ]
    for step in steps:
        step.url = reverse(step.url, args=[step.row.pk]) if step.row else ""
        step.current = step.row == item
    accepted = quote and quote.status == Quote.ACCEPTED
    if deal and not quote:
        steps[1].add = f"{reverse('crm:quote_create', args=[slug])}?deal={deal.pk}"
    if accepted and quote.total_monthly and not contract:
        steps[2].add = f"{reverse('crm:contract_create', args=[slug])}?quote={quote.pk}"
    if not invoice and (accepted or (contract and contract.status == Contract.ACTIVE)):
        steps[3].add = reverse("crm:invoice_create", args=[slug])
    return steps
