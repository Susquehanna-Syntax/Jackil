"""Pages for invoices, credit notes and what is owed."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import F
from django.forms import model_to_dict
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import invoices as billing
from .access import (
    can_add_companies,
    companies,
    company_or_404,
    crm_page,
    invoice_or_404,
    invoices,
)
from .accounting_views import in_books
from .chain import chain
from .drafts import draft_for
from .forms import InvoiceForm, InvoiceLineForm, InvoiceLines, PaymentForm, VoidForm
from .models import Invoice, Payment
from .pdf import invoice_pdf
from .quote_views import line_editor
from .tables import INVOICES, arrange

OPEN, OVERDUE = "open", "overdue"
FILTERS = [
    (Invoice.DRAFT, "Drafts"),
    (OPEN, "Not paid"),
    (OVERDUE, "Overdue"),
    (Invoice.PAID, "Paid"),
    (Invoice.VOID, "Void"),
]


def _admin(request):
    """Taking back what was billed is for admins."""
    if request.user.role != "admin":
        raise PermissionDenied


@crm_page
def invoice_list(request):
    rows, status = invoices(request), request.GET.get("status", "")
    if status in (OPEN, OVERDUE):
        rows = rows.filter(status=Invoice.SENT)
        if status == OVERDUE:
            rows = rows.filter(due_date__lt=timezone.localdate())
    elif status in dict(FILTERS):
        rows = rows.filter(status=status)
    rows = rows.select_related("organization").defer("pdf")
    # Drafts first: they wait for somebody. Then by number.
    rows = rows.order_by(F("sent_at").desc(nulls_first=True), "-pk")
    rows, context = arrange(request, rows, INVOICES)
    context |= {
        "page": Paginator(rows, 50).get_page(request.GET.get("page")),
        "statuses": FILTERS,
        "status": status,
        "owner": can_add_companies(request),
    }
    return render(request, "crm/invoice_list.html", context)


@crm_page
def receivables(request):
    columns, rows, totals = billing.aging(invoices(request))
    context = {"columns": columns, "rows": rows, "totals": totals}
    return render(request, "crm/receivables.html", context)


@crm_page
def invoice_new(request):
    slug = request.GET.get("company", "")
    if slug:
        return redirect("crm:invoice_create", company_or_404(request, slug).slug)
    context = {
        "companies": companies(request).order_by("name"),
        "title": "New invoice",
        "back": "crm:invoice_list",
        "back_name": "Invoices",
    }
    return render(request, "crm/pick_company.html", context)


@crm_page
def invoice_create(request, slug):
    """An empty invoice, or one with everything there is to bill."""
    company = company_or_404(request, slug)
    if request.method != "POST":
        return render(request, "crm/invoice_new.html", {"company": company})
    if "open" in request.POST:
        invoice = draft_for(company, request.user)
        if invoice is None:
            messages.info(request, "There is nothing to bill right now.")
            return redirect("crm:invoice_create", company.slug)
    else:
        invoice = billing.create(company, [], request.user)
    return redirect("crm:invoice_edit", invoice.pk)


@crm_page
def invoice_edit(request, pk):
    invoice = invoice_or_404(request, pk)
    if invoice.status != Invoice.DRAFT:
        return redirect("crm:invoice_detail", pk)
    form = InvoiceForm(request.POST or None, instance=invoice)
    names = InvoiceLineForm._meta.fields
    initial = [model_to_dict(line, names) | {"kept": line.pk} for line in invoice.lines.all()]
    lines = InvoiceLines(request.POST or None, initial=initial, prefix="lines")
    if request.method == "POST" and form.is_valid() and lines.is_valid():
        try:
            billing.save(invoice, lines.lines())
        except ValidationError as refused:  # sent from another window meanwhile
            messages.error(request, " ".join(refused.messages))
        else:
            messages.success(request, f"{invoice.name} saved.")
        return redirect("crm:invoice_detail", pk)
    context = {"form": form, "lines": lines, "invoice": invoice, "company": invoice.organization}
    return render(request, "crm/invoice_editor.html", context | line_editor())


@crm_page
def invoice_detail(request, pk):
    invoice = invoice_or_404(request, pk)
    payments = list(invoice.payments.select_related("credit", "created_by"))
    sent = invoice.status in (Invoice.SENT, Invoice.PAID) and not invoice.credit_of_id
    context = {
        "invoice": invoice,
        "company": invoice.organization,
        "chain": chain(invoice),
        "lines": invoice.lines.all(),
        "payments": payments,
        "goes_to": billing.address(invoice),
        "admin": request.user.role == "admin",
        "may_credit": sent,
        "may_pay": sent and invoice.balance,
        "may_void": invoice.status == Invoice.SENT and not payments,
        "books": in_books(invoice),
    }
    return render(request, "crm/invoice_detail.html", context)


@crm_page
def invoice_file(request, pk):
    invoice = invoice_or_404(request, pk)
    # What was sent is kept, so a new logo or address does not change it.
    answer = HttpResponse(
        bytes(invoice.pdf) or invoice_pdf(invoice), content_type="application/pdf"
    )
    answer["Content-Disposition"] = f'inline; filename="{invoice.file_name}"'
    return answer


def _act(request, done, act, *args):
    """Call ``act(*args)``. True, and the message *done*, when it went through;
    False, and the reason, when it was refused."""
    try:
        act(*args)
    except ValidationError as refused:
        messages.error(request, " ".join(refused.messages))
        return False
    messages.success(request, done)
    return True


@crm_page
@require_POST
def invoice_send(request, pk):
    invoice = invoice_or_404(request, pk)
    _act(request, "It is on its way.", billing.send, invoice, request.user)
    return redirect("crm:invoice_detail", pk)


@crm_page
@require_POST
def invoice_issue(request, pk):
    invoice = invoice_or_404(request, pk)
    _act(request, "It has its number now.", billing.issue, invoice, request.user)
    return redirect("crm:invoice_detail", pk)


@crm_page
@require_POST
def invoice_delete(request, pk):
    invoice = invoice_or_404(request, pk)
    if _act(request, "Draft deleted.", billing.delete, invoice):
        return redirect("crm:company_detail", invoice.organization.slug)
    return redirect("crm:invoice_detail", pk)


@crm_page
def invoice_void(request, pk):
    _admin(request)
    invoice, form = invoice_or_404(request, pk), VoidForm(request.POST or None)
    if form.is_valid():
        reason = form.cleaned_data["reason"]
        _act(request, f"{invoice.name} is void.", billing.void, invoice, reason)
        return redirect("crm:invoice_detail", pk)
    context = {"form": form, "title": f"Void {invoice.name}", "company": invoice.organization}
    return render(request, "crm/form.html", context)


def _new_draft(request, pk, make):
    invoice = invoice_or_404(request, pk)
    try:
        draft = make(invoice, request.user)
    except ValidationError as refused:
        messages.error(request, " ".join(refused.messages))
        return redirect("crm:invoice_detail", pk)
    return redirect("crm:invoice_edit", draft.pk)


@crm_page
@require_POST
def invoice_credit(request, pk):
    _admin(request)
    return _new_draft(request, pk, billing.credit)


@crm_page
@require_POST
def invoice_copy(request, pk):
    if invoice_or_404(request, pk).credit_of_id:
        raise Http404
    return _new_draft(request, pk, billing.copy)


@crm_page
def payment_create(request, pk):
    invoice = invoice_or_404(request, pk)
    form = PaymentForm(request.POST or None, invoice=invoice)
    if form.is_valid():
        try:
            billing.pay(invoice, user=request.user, **form.cleaned_data)
        except ValidationError as refused:
            form.add_error("amount", refused)
        else:
            messages.success(request, "Saved.")
            return redirect("crm:invoice_detail", pk)
    title = "Refund for" if invoice.balance < 0 else "Payment for"
    context = {"form": form, "title": f"{title} {invoice.name}", "company": invoice.organization}
    return render(request, "crm/form.html", context)


@crm_page
@require_POST
def payment_delete(request, pk):
    _admin(request)
    rows = Payment.objects.filter(invoice__in=invoices(request)).select_related("invoice")
    payment = get_object_or_404(rows, pk=pk)
    _act(request, "Payment removed.", billing.unpay, payment)
    return redirect("crm:invoice_detail", payment.invoice_id)
