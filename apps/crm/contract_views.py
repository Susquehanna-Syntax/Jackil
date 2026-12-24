"""Pages for contracts and the hours used of them."""

from datetime import date, timedelta

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.forms import model_to_dict
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import contracts as running
from .access import (
    companies,
    company_or_404,
    contract_or_404,
    contracts,
    crm_page,
    quotes,
)
from .chain import chain
from .forms import ContractForm, ContractLineForm, ContractLines
from .models import Contract, Quote
from .quote_views import line_editor
from .tables import CONTRACTS, arrange


@crm_page
def contract_list(request):
    status = request.GET.get("status", Contract.ACTIVE)
    rows = contracts(request).select_related("organization")
    if status in dict(Contract.STATUS_CHOICES):
        rows = rows.filter(status=status)
    rows, context = arrange(request, rows, CONTRACTS)
    page = Paginator(rows, 50).get_page(request.GET.get("page"))
    for contract in page:
        contract.usage = running.usage(contract)
    context |= {"page": page, "statuses": Contract.STATUS_CHOICES, "status": status}
    return render(request, "crm/contract_list.html", context)


@crm_page
def contract_new(request):
    slug = request.GET.get("company", "")
    if slug:
        return redirect("crm:contract_create", company_or_404(request, slug).slug)
    context = {
        "companies": companies(request).order_by("name"),
        "title": "New contract",
        "back": "crm:contract_list",
        "back_name": "Contracts",
    }
    return render(request, "crm/pick_company.html", context)


@crm_page
def contract_create(request, slug):
    contract = Contract(organization=company_or_404(request, slug))
    lines, wanted = [], request.GET.get("quote", "")
    if wanted.isdecimal():
        # What is paid every month was agreed there already.
        rows = quotes(request).filter(organization=contract.organization, status=Quote.ACCEPTED)
        contract.quote = rows.filter(pk=wanted).first()
    if contract.quote:
        contract.title, contract.kind = contract.quote.title, Contract.RECURRING
        lines = contract.quote.lines.filter(recurring=True)
    return _editor(request, contract, lines)


@crm_page
def contract_edit(request, pk):
    contract = contract_or_404(request, pk)
    if contract.status not in (Contract.DRAFT, Contract.ACTIVE):
        return redirect("crm:contract_detail", pk)
    return _editor(request, contract, contract.lines.all())


def _editor(request, contract, lines):
    form = ContractForm(request.POST or None, instance=contract)
    initial = [model_to_dict(line, ContractLineForm._meta.fields) for line in lines]
    lines = ContractLines(request.POST or None, initial=initial, prefix="lines")
    if request.method == "POST" and form.is_valid() and lines.is_valid():
        if contract.kind == Contract.RECURRING and not lines.lines():
            form.add_error(None, "Add at least one service below.")
        else:
            try:
                running.save(contract, lines.lines(), request.user)
            except ValidationError as refused:
                form.add_error(None, refused)
            else:
                messages.success(request, f"{contract.number} saved.")
                return redirect("crm:contract_detail", contract.pk)
    context = {
        "form": form,
        "lines": lines,
        "contract": contract,
        "company": contract.organization,
        "only": form.ONLY,
    }
    return render(request, "crm/contract_editor.html", context | line_editor())


def _month(text):
    """The first day of "2026-12", or None."""
    try:
        return date.fromisoformat(f"{text}-01")
    except ValueError:
        return None


@crm_page
def contract_detail(request, pk):
    contract = contract_or_404(request, pk)
    # The last day of that month: the contract may start in the middle of it.
    asked = _month(request.GET.get("month", ""))
    today = timezone.localdate()
    if asked and asked <= today:
        asked = min(running.next_month(asked) - timedelta(days=1), today)
    else:
        asked = today
    usage = running.usage(contract, asked)
    context = {"contract": contract, "company": contract.organization, "usage": usage}
    if usage:
        rows = running.entries(contract, usage.start, usage.end)
        rows = rows.order_by("-entry_date", "-pk")
        context["page"] = Paginator(rows, 50).get_page(request.GET.get("page"))
        if contract.kind == Contract.RETAINER:
            month = running.month_of(usage.start)
            last = running.month_of(min(contract.end or today, today))
            before = month - timedelta(days=1)
            context["before"] = before if month > contract.start else None
            context["after"] = running.next_month(month) if month < last else None
            context["month"] = month
    context["chain"] = chain(contract)
    context["lines"] = contract.lines.all()
    context["monthly"] = contract.monthly_fee + sum(line.net for line in context["lines"])
    return render(request, "crm/contract_detail.html", context)


def _act(request, pk, done, act):
    """Call ``act(contract)`` and go back to it. *done* is the message when it went
    through, with {} for the contract's number."""
    contract = contract_or_404(request, pk)
    try:
        act(contract)
    except ValidationError as refused:
        messages.error(request, " ".join(refused.messages))
    else:
        messages.success(request, done.format(contract.number))
    return redirect("crm:contract_detail", pk)


@crm_page
@require_POST
def contract_activate(request, pk):
    return _act(request, pk, "{} is active.", running.activate)


@crm_page
@require_POST
def contract_cancel(request, pk):
    return _act(request, pk, "{} is cancelled.", running.cancel)
