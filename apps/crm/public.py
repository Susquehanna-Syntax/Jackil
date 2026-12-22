"""Quotes as the client sees them (see public_urls).

Whoever has the link may read and answer that one quote. Its token is 32 random
bytes, so it is not guessed; the limit below keeps one visitor from keeping the
server busy. Nothing here says whether a token was ever valid.
"""

from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_http_methods

from apps.accounts.throttle import client_ip
from apps.licensing import service as licensing

from . import answers, invoices
from .access import contracts_for_client, invoices_for_client, quotes_for_client
from .contracts import usage
from .forms import AnswerForm
from .models import CrmSettings, Quote

#: Requests in one minute from one address, and for one quote. The second one
#: holds behind a proxy too, where the visitor's address may not be known.
PER_MINUTE = 60


def _too_many(key):
    key = f"crm-quote:{key}"
    cache.add(key, 0, 60)
    try:
        return cache.incr(key) > PER_MINUTE
    except ValueError:  # it ran out between the two
        return False


def client_page(view):
    """No page of ours without the CRM, and nothing of it kept by a browser,
    a proxy or a search engine."""

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not licensing.has_feature("crm"):
            raise Http404
        ip = client_ip(request)
        if ip and _too_many(ip):
            answer = HttpResponse("Too many requests. Try again in a minute.", status=429)
            answer["Retry-After"] = "60"
        else:
            answer = view(request, *args, **kwargs)
        answer["Cache-Control"] = "no-store, private"
        answer["X-Robots-Tag"] = "noindex, nofollow"
        # The address is the key: no other site is told it.
        answer["Referrer-Policy"] = "same-origin"
        return answer

    return wrapped


def _by_token(token):
    quote = answers.by_token(token)
    if quote is None:
        raise Http404("No such quote.")
    return quote


@client_page
@require_http_methods(["GET", "POST"])
def quote(request, token):
    found = _by_token(token)
    if _too_many(found.pk):
        return HttpResponse("Too many requests. Try again in a minute.", status=429)
    return _page(request, found, ("quotes:quote", token), ("quotes:quote_file", token))


@client_page
@require_GET
def quote_file(request, token):
    return _file(_by_token(token))


@login_required
@client_page
@require_GET
def billing(request):
    quotes = quotes_for_client(request.user).select_related("organization").defer("pdf")
    contracts = list(contracts_for_client(request.user))
    for contract in contracts:
        contract.usage = usage(contract)
    context = {
        "quotes": quotes,
        "contracts": contracts,
        "invoices": invoices_for_client(request.user).defer("pdf"),
    }
    return render(request, "crm/public/list.html", context)


@client_page
@require_GET
def invoice(request, token):
    found = _invoice(token)
    if _too_many(f"invoice-{found.pk}"):
        return HttpResponse("Too many requests. Try again in a minute.", status=429)
    context = {
        "invoice": found,
        "own": CrmSettings.get_solo(),
        "lines": found.lines.all(),
        "token": token,
    }
    return render(request, "crm/public/invoice.html", context)


def _invoice(token):
    found = invoices.by_token(token)
    if found is None:
        raise Http404("No such invoice.")
    return found


@client_page
@require_GET
def invoice_file(request, token):
    return _pdf(_invoice(token))


@login_required
@client_page
@require_GET
def my_invoice_file(request, pk):
    found = invoices_for_client(request.user).filter(pk=pk).first()
    if found is None:
        raise Http404("No such invoice.")
    return _pdf(found)


def _mine(request, pk):
    quote = quotes_for_client(request.user).filter(pk=pk).first()
    if quote is None:
        raise Http404("No such quote.")
    return quote


@login_required
@client_page
@require_http_methods(["GET", "POST"])
def my_quote(request, pk):
    return _page(request, _mine(request, pk), ("quotes:my_quote", pk), ("quotes:my_quote_file", pk))


@login_required
@client_page
@require_GET
def my_quote_file(request, pk):
    return _file(_mine(request, pk))


def _page(request, quote, here, pdf):
    form, refused = AnswerForm(request.POST or None), ""
    if form.is_valid():
        data = form.cleaned_data
        try:
            answers.answer(
                quote,
                accepted=data["decision"] == "accept",
                name=data["name"],
                reason=data["reason"] if data["decision"] == "decline" else "",
                user=request.user if request.user.is_authenticated else None,
                ip=client_ip(request),
                agent=request.META.get("HTTP_USER_AGENT", ""),
            )
        except ValidationError as error:  # answered in another window meanwhile
            refused = " ".join(error.messages)
        else:
            return redirect(*here)
    closed = answers.closed_because(quote)
    return render(
        request,
        "crm/public/quote.html",
        {
            "quote": quote,
            "own": CrmSettings.get_solo(),
            "closed": closed,
            # An offer that no longer stands is not shown any more.
            "readable": closed in ("", Quote.ACCEPTED, Quote.DECLINED),
            "lines": quote.lines.all(),
            "form": form,
            "refused": refused,
            "pdf": pdf,
        },
    )


def _file(quote):
    if answers.closed_because(quote) not in ("", Quote.ACCEPTED, Quote.DECLINED):
        raise Http404
    return _pdf(quote)


def _pdf(document):
    answer = HttpResponse(bytes(document.pdf), content_type="application/pdf")
    answer["Content-Disposition"] = f'inline; filename="{document.file_name}"'
    return answer


@require_GET
def logo(request):
    """On a page for people who are not signed in, so it is for everybody."""
    picture = bytes(CrmSettings.get_solo().logo) if licensing.has_feature("crm") else b""
    if not picture:
        raise Http404
    return HttpResponse(picture, content_type="image/png")
