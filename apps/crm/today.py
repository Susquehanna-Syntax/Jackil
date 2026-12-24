"""What needs the reader now, across every company they work for."""

from datetime import timedelta
from decimal import Decimal

from django.core.paginator import Paginator
from django.shortcuts import render
from django.utils import timezone

from .access import companies, contracts, crm_page, invoices, quotes
from .company_page import open_tasks
from .models import Activity, Contract, Invoice, Quote

#: How many rows a card shows. The tab of its topic has them all.
SHOWN = 5


def _late(request):
    rows = invoices(request).filter(status=Invoice.SENT, due_date__lt=timezone.localdate())
    return rows.select_related("organization").defer("pdf").order_by("due_date", "pk")


def _renewing(request):
    """Contracts whose last day to give notice is near."""
    rows = contracts(request).filter(status=Contract.ACTIVE).exclude(end=None)
    # At most a year of notice; is_expiring knows the exact day.
    rows = rows.filter(end__lte=timezone.localdate() + timedelta(days=396))
    rows = rows.select_related("organization").order_by("end", "pk")
    return [contract for contract in rows if contract.is_expiring]


@crm_page
def today(request):
    mine = Activity.objects.filter(organization__in=companies(request), owner=request.user)
    late = list(_late(request))
    waiting = quotes(request).filter(status=Quote.SENT, valid_until__gte=timezone.localdate())
    drafts = invoices(request).filter(status=Invoice.DRAFT)
    context = {
        "page": Paginator(open_tasks(mine), 50).get_page(request.GET.get("page")),
        "late": late[:SHOWN],
        "late_sum": sum((invoice.balance for invoice in late), Decimal(0)),
        "late_more": len(late) > SHOWN,
        "waiting": waiting.select_related("organization").defer("pdf").order_by("sent_at")[:SHOWN],
        "renewing": _renewing(request)[:SHOWN],
        "drafts": drafts.count(),
    }
    return render(request, "crm/today.html", context)
