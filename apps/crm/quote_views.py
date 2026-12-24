"""Pages for quotes, the catalog they pick from and the settings they show."""

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.forms import model_to_dict
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.tenancy.addresses import mailed_url
from apps.tenancy.models import Organization

from . import answers, stripe
from . import quotes as writing
from .access import (
    can_add_companies,
    companies,
    company_or_404,
    crm_page,
    owner_page,
    quote_or_404,
    quotes,
)
from .chain import chain
from .forms import (
    AnswerForm,
    CatalogForm,
    LineForm,
    QuoteForm,
    QuoteLines,
    SettingsForm,
    StripeForm,
    TaxRateForm,
)
from .models import AccountingConnection, CatalogItem, CrmSettings, Quote, TaxRate
from .pdf import quote_pdf
from .tables import QUOTES, arrange


@crm_page
def quote_list(request):
    rows, status = quotes(request), request.GET.get("status", "")
    if status in dict(Quote.STATUS_CHOICES):
        rows = rows.filter(status=status)
    rows, context = arrange(request, rows, QUOTES)
    # The PDFs are large and not on this page.
    rows = rows.select_related("organization").defer("pdf")
    return render(
        request,
        "crm/quote_list.html",
        context
        | {
            "page": Paginator(rows, 50).get_page(request.GET.get("page")),
            "statuses": Quote.STATUS_CHOICES,
            "status": status,
            "owner": can_add_companies(request),
        },
    )


@crm_page
def quote_new(request):
    """Which company it is for. The quote itself is written on the company's page."""
    slug = request.GET.get("company", "")
    if slug:
        return redirect("crm:quote_create", company_or_404(request, slug).slug)
    context = {
        "companies": companies(request).order_by("name"),
        "title": "New quote",
        "back": "crm:quote_list",
        "back_name": "Quotes",
    }
    return render(request, "crm/pick_company.html", context)


@crm_page
def quote_create(request, slug):
    quote = Quote(organization=company_or_404(request, slug))
    wanted = request.GET.get("deal", "")
    if wanted.isdecimal():
        quote.deal = quote.organization.crm_deals.filter(pk=wanted).first()
        quote.title = quote.deal.title if quote.deal else ""
        quote.contact = quote.deal.contact if quote.deal else None
    return _editor(request, quote)


@crm_page
def quote_edit(request, pk):
    quote = quote_or_404(request, pk)
    if quote.status != Quote.DRAFT:
        return redirect("crm:quote_detail", pk)
    return _editor(request, quote)


def _editor(request, quote):
    form = QuoteForm(
        request.POST or None, instance=quote, may_start_projects=request.user.role == "admin"
    )
    names = LineForm._meta.fields
    initial = [model_to_dict(line, names) for line in quote.lines.all()] if quote.pk else []
    lines = QuoteLines(request.POST or None, initial=initial, prefix="lines")
    if request.method == "POST" and form.is_valid() and lines.is_valid():
        try:
            writing.save(quote, lines.lines(), request.user)
        except ValidationError as refused:  # sent from another window meanwhile
            messages.error(request, " ".join(refused.messages))
        else:
            messages.success(request, f"{quote.name} saved.")
        return redirect("crm:quote_detail", quote.pk)
    context = {"form": form, "lines": lines, "quote": quote, "company": quote.organization}
    return render(request, "crm/quote_editor.html", context | line_editor())


def line_editor():
    """What _lines_editor.html picks new lines from."""
    catalog = CatalogItem.objects.filter(active=True).select_related("tax_rate")
    return {
        "catalog": [
            {
                "id": item.pk,
                "name": item.name,
                "description": item.description or item.name,
                "price": str(item.unit_price),
                "tax": _plain(item.tax_rate.percent) if item.tax_rate else "0",
                "monthly": item.kind == CatalogItem.MONTHLY,
            }
            for item in catalog
        ],
        "default_tax": _plain(TaxRate.default_percent()),
    }


def _plain(number):
    return f"{number.normalize():f}" if number else "0"


@crm_page
def quote_detail(request, pk):
    quote = quote_or_404(request, pk)
    return render(
        request,
        "crm/quote_detail.html",
        {
            "quote": quote,
            "company": quote.organization,
            "chain": chain(quote),
            "lines": quote.lines.all(),
            "newer": writing.replaced_by(quote),
            "answer": getattr(quote, "answer", None),
            "open": quote.status == Quote.SENT and not answers.closed_because(quote),
            "may_revise": quote.status in (Quote.SENT, Quote.DECLINED, Quote.EXPIRED),
        },
    )


@crm_page
def quote_file(request, pk):
    quote = quote_or_404(request, pk)
    # What was sent is kept, so a new logo or address does not change it.
    answer = HttpResponse(bytes(quote.pdf) or quote_pdf(quote), content_type="application/pdf")
    answer["Content-Disposition"] = f'inline; filename="{quote.file_name}"'
    return answer


def _act(request, pk, done, act, *args, **kwargs):
    """Call ``act(quote, ...)`` and return the quote it left. *done* is the message
    when it went through, with {} for the quote's name."""
    quote = quote_or_404(request, pk)
    try:
        quote = act(quote, *args, **kwargs)
    except ValidationError as refused:
        messages.error(request, " ".join(refused.messages))
    else:
        messages.success(request, done.format(quote.name))
    return quote


@crm_page
@require_POST
def quote_sent(request, pk):
    _act(request, pk, "{} is marked as sent.", writing.mark_sent)
    return redirect("crm:quote_detail", pk)


@crm_page
@require_POST
def quote_send(request, pk):
    _act(request, pk, "{} is on its way.", answers.send)
    return redirect("crm:quote_detail", pk)


@crm_page
def quote_answer(request, pk):
    """Write down what the client said on the phone or in an email."""
    quote = quote_or_404(request, pk)
    form = AnswerForm(request.POST or None, by_staff=True)
    if form.is_valid():
        data = form.cleaned_data
        decided = {
            "accepted": data["decision"] == "accept",
            "name": data["name"],
            "reason": data["reason"],
            "user": request.user,
            "by_staff": True,
        }
        _act(request, pk, "Answer to {} saved.", answers.answer, **decided)
        return redirect("crm:quote_detail", pk)
    context = {"form": form, "title": f"The answer to {quote.name}", "company": quote.organization}
    return render(request, "crm/form.html", context)


@crm_page
@require_POST
def quote_revise(request, pk):
    quote = _act(request, pk, "{} is a draft.", writing.revise, request.user)
    return redirect("crm:quote_edit", quote.pk)


@crm_page
@require_POST
def quote_duplicate(request, pk):
    quote = _act(request, pk, "{} is a copy.", writing.duplicate, request.user)
    return redirect("crm:quote_edit", quote.pk)


@owner_page
def crm_settings(request):
    own = CrmSettings.get_solo()
    form = SettingsForm(request.POST or None, request.FILES or None, instance=own)
    if form.is_valid():
        form.save()
        messages.success(request, "Settings saved.")
        return redirect("crm:settings")
    context = {
        "form": form,
        "own": own,
        "rates": TaxRate.objects.all(),
        "books": AccountingConnection.current(),
    }
    return render(request, "crm/settings.html", context)


@owner_page
def stripe_settings(request):
    own = CrmSettings.get_solo()
    if request.method == "POST" and "turn_off" in request.POST:
        own.stripe_secret_key = own.stripe_webhook_secret = ""
        own.save(update_fields=["stripe_secret_key", "stripe_webhook_secret"])
        messages.success(request, "Card payments are off.")
        return redirect("crm:stripe")
    form = StripeForm(request.POST or None, own=own)
    if form.is_valid():
        form.save()
        messages.success(request, "Saved. Invoices can be paid by card now.")
        return redirect("crm:stripe")
    problem = ""
    if stripe.is_on(own) and not form.is_bound:
        try:
            stripe.check(own.stripe_secret_key)
        except stripe.StripeError as exc:
            problem = str(exc)
    context = {
        "form": form,
        "on": stripe.is_on(own),
        "problem": problem,
        "test_mode": "_test_" in own.stripe_secret_key[:9],
        "webhook": mailed_url(Organization.default(), "quotes:stripe_webhook"),
        "events": stripe.PAID_EVENTS,
    }
    return render(request, "crm/stripe.html", context)


@owner_page
def settings_logo(request):
    logo = bytes(CrmSettings.get_solo().logo)
    if not logo:
        raise Http404
    return HttpResponse(logo, content_type="image/png")


@owner_page
def catalog(request):
    items = CatalogItem.objects.select_related("tax_rate").order_by("-active", "name")
    return render(request, "crm/catalog.html", {"items": items})


@owner_page
def catalog_edit(request, pk=None):
    item = get_object_or_404(CatalogItem, pk=pk) if pk else None
    title = f"Edit {item}" if item else "New on the price list"
    return _simple(request, CatalogForm, item, title, "crm:catalog", "Price list")


@owner_page
def tax_rate_edit(request, pk=None):
    rate = get_object_or_404(TaxRate, pk=pk) if pk else None
    if rate and "delete" in request.POST:
        # Quotes keep the percentage they were written with.
        rate.delete()
        messages.success(request, "Deleted.")
        return redirect("crm:settings")
    title = f"Edit {rate.name}" if rate else "New tax rate"
    return _simple(request, TaxRateForm, rate, title, "crm:settings", "CRM settings")


def _simple(request, form_class, instance, title, back, back_name):
    form = form_class(request.POST or None, instance=instance)
    if form.is_valid():
        form.save()
        messages.success(request, "Saved.")
        return redirect(back)
    context = {"form": form, "title": title, "back": back, "back_name": back_name}
    deletes = instance is not None and form_class is TaxRateForm
    return render(request, "crm/simple_form.html", context | {"deletes": deletes})
