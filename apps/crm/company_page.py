"""A company's page: an overview, then a tab for every topic of the CRM."""

from django.core.paginator import Paginator
from django.shortcuts import render
from django.urls import reverse

from apps.tenancy.addresses import path_in
from apps.tickets.models import Ticket
from apps.tickets.services import CLOSED_STATUSES

from .access import company_or_404, contacts, crm_page, team_of
from .contracts import usage
from .models import Activity, CompanyProfile, Contract, Deal, Invoice, Quote, Stage
from .tables import CONTRACTS, DEALS, INVOICES, QUOTES, arrange
from .timeline import Timeline

#: How many rows of a topic the overview shows.
PEEK = 5
PAGE = 50


def open_tasks(rows):
    tasks = rows.filter(kind=Activity.TASK, done_at=None)
    return tasks.select_related("contact", "owner", "organization").order_by("due_at", "pk")


def with_usage(found):
    found = list(found)
    for contract in found:
        contract.usage = usage(contract)
    return found


def with_addresses(request, tickets):
    """*tickets*, each with its address in its own organization."""
    for ticket in tickets:
        ticket.address = path_in(
            request, ticket.organization, "tickets:ticket_detail", pk=ticket.pk
        )
    return tickets


def _addressed(request, entries):
    """Timeline *entries*, where those about a ticket link to it."""
    with_addresses(
        request, [entry["row"] for entry in entries if entry["kind"] in ("opened", "resolved")]
    )
    return entries


def _people(request, company):
    people = contacts(request).filter(organization=company, is_active=True)
    people = people.select_related("crm_contact")
    return people.order_by("-crm_contact__primary", "first_name", "username")


def _tickets(company):
    rows = Ticket.objects.for_org(company).select_related("organization")
    return rows.order_by("-created_at")


# ---- one function per tab: (request, company) -> what its template shows


def _page(request, rows):
    return Paginator(rows, PAGE).get_page(request.GET.get("page"))


def _overview(request, company):
    profile = CompanyProfile.of(company)
    invoices = Invoice.objects.for_org(company).defer("pdf")
    running = Contract.objects.for_org(company).filter(status=Contract.ACTIVE)
    deals = Deal.objects.for_org(company).filter(stage__kind=Stage.OPEN)
    return {
        "profile": profile,
        "tasks": open_tasks(Activity.objects.for_org(company)),
        "deals": deals.select_related("stage")[:PEEK],
        "unpaid": invoices.filter(status__in=(Invoice.DRAFT, Invoice.SENT))[:PEEK],
        "contracts": with_usage(running[:PEEK]),
        "people": _people(request, company)[:PEEK],
        "team": team_of(company).order_by("username"),
    }


def _deals(request, company):
    rows = Deal.objects.for_org(company).select_related("stage", "owner")
    rows, context = arrange(request, rows, DEALS)
    return context | {"page": _page(request, rows)}


def _quotes(request, company):
    rows, context = arrange(request, Quote.objects.for_org(company).defer("pdf"), QUOTES)
    return context | {"page": _page(request, rows)}


def _contracts(request, company):
    rows, context = arrange(request, Contract.objects.for_org(company), CONTRACTS)
    page = _page(request, rows)
    with_usage(page.object_list)
    return context | {"page": page}


def _invoices(request, company):
    rows, context = arrange(request, Invoice.objects.for_org(company).defer("pdf"), INVOICES)
    return context | {"page": _page(request, rows)}


def _everybody(request, company):
    return {"page": _page(request, _people(request, company))}


def _their_tickets(request, company):
    page = _page(request, _tickets(company))
    with_addresses(request, page.object_list)
    return {"page": page}


def _history(request, company):
    page = _page(request, Timeline(company))
    _addressed(request, page.object_list)
    return {"page": page}


#: The word in the address -> its name, what it shows and how many there are.
TOPICS = {
    "deals": ("Deals", _deals, lambda request, company: Deal.objects.for_org(company)),
    "quotes": ("Quotes", _quotes, lambda request, company: Quote.objects.for_org(company)),
    "contracts": (
        "Contracts",
        _contracts,
        lambda request, company: Contract.objects.for_org(company),
    ),
    "invoices": ("Invoices", _invoices, lambda request, company: Invoice.objects.for_org(company)),
    "people": ("People", _everybody, _people),
    # The number is of those still open: the ones somebody waits for.
    "tickets": (
        "Tickets",
        _their_tickets,
        lambda request, company: _tickets(company).exclude(status__in=CLOSED_STATUSES),
    ),
    "history": ("History", _history, None),
}


def _tabs(request, company, topic):
    tabs = [
        {
            "label": "Overview",
            "url": reverse("crm:company_detail", args=[company.slug]),
            "active": not topic,
        }
    ]
    for word, (label, _, rows) in TOPICS.items():
        tabs.append(
            {
                "label": label,
                "url": reverse("crm:company_topic", args=[company.slug, word]),
                "active": word == topic,
                "count": (rows(request, company).count() or None) if rows else None,
            }
        )
    return tabs


@crm_page
def company_detail(request, slug, topic=""):
    company = company_or_404(request, slug)
    show = TOPICS[topic][1] if topic else _overview
    context = {
        "company": company,
        "profile": CompanyProfile.of(company),
        "tabs": _tabs(request, company, topic),
        "topic": topic,
        "body": f"crm/company/{topic or 'overview'}.html",
    }
    return render(request, "crm/company_detail.html", context | show(request, company))
