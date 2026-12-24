"""Card payments through Stripe Checkout.

The client types their card in on Stripe's own page, so no card data ever comes
here. Stripe says that somebody paid by calling our webhook, and only that writes
a payment down: a browser that comes back from there proves nothing.
"""

import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import Q

from apps.api.outbound import AddressRefused, open_url
from apps.tenancy.addresses import mailed_url

from .access import team_of
from .invoices import by_token, receive, token
from .models import CompanyProfile, CrmSettings, Invoice
from .notices import tell

logger = logging.getLogger("jackil.crm")

API = "https://api.stripe.com/v1/"
VERSION = "2024-06-20"
TIMEOUT = 10
#: How old a webhook may be, in seconds: an overheard one cannot be sent again later.
TOLERANCE = 300
#: How long the payment page works, in seconds. Stripe takes 30 minutes to a day.
OPEN_FOR = 3600

ZERO_DECIMAL = frozenset(
    "BIF CLP DJF GNF JPY KMF KRW MGA PYG RWF VND VUV XAF XOF XPF".split()  # noqa: SIM905
)
THREE_DECIMAL = frozenset({"BHD", "JOD", "KWD", "OMR", "TND"})
#: Sent with two decimals, which have to be zeros.
WHOLE_ONLY = frozenset({"ISK", "UGX"})

PAID_EVENTS = ("checkout.session.completed", "checkout.session.async_payment_succeeded")


class StripeError(Exception):
    """Stripe said no or did not answer. The text is fit to show an admin."""


def is_on(own=None):
    own = own or CrmSettings.get_solo()
    return bool(own.stripe_secret_key and own.stripe_webhook_secret)


def can_pay(invoice, own=None):
    return (
        invoice.status == Invoice.SENT
        and not invoice.credit_of_id
        and invoice.balance > 0
        and is_on(own)
    )


def _factor(currency):
    if currency in ZERO_DECIMAL:
        return 1
    return 1000 if currency in THREE_DECIMAL else 100


def minor(amount, currency):
    """*amount* the way Stripe counts it: 10.99 USD is 1099, 500 JPY is 500."""
    units = amount * _factor(currency)
    whole = amount if currency in WHOLE_ONLY else units
    if whole != whole.to_integral_value():
        raise StripeError(f"{amount} {currency} cannot be paid by card: use a whole amount.")
    return int(units)


def major(units, currency):
    return Decimal(units) / _factor(currency)


def _call(path, fields=None, *, key):
    """GET *path*, or POST *fields* to it. The key is in no message and no log."""
    request = urllib.request.Request(
        API + path,
        data=None if fields is None else urllib.parse.urlencode(fields).encode(),
        headers={"Authorization": f"Bearer {key}", "Stripe-Version": VERSION},
    )
    try:
        with open_url(request, TIMEOUT, allow_private=True) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise StripeError("Stripe does not accept this key, or it may not do this.") from None
        raise StripeError(f"Stripe refused it ({exc.code}{_reason(exc)}).") from None
    except (OSError, ValueError, AddressRefused):
        raise StripeError("Stripe could not be reached.") from None


def _reason(response):
    """Stripe's short code for what is wrong. Its long text can repeat what we sent."""
    try:
        code = json.load(response)["error"].get("code")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ""
    return f", {code}" if isinstance(code, str) and code.isidentifier() else ""


def check(key):
    """StripeError unless Stripe takes *key*."""
    _call("balance", key=key)


def checkout_url(invoice):
    """Stripe's page to pay what is open on *invoice*."""
    own, currency = CrmSettings.get_solo(), settings.CRM_CURRENCY
    ours = token(invoice)
    back = mailed_url(invoice.organization, "quotes:invoice", token=ours)
    session = _call(
        "checkout/sessions",
        {
            "mode": "payment",
            "line_items[0][quantity]": 1,
            "line_items[0][price_data][currency]": currency.lower(),
            "line_items[0][price_data][unit_amount]": minor(invoice.balance, currency),
            "line_items[0][price_data][product_data][name]": f"Invoice {invoice.name}",
            "client_reference_id": invoice.pk,
            # Signed, so that a sale of something else in the same account, or of
            # another Jackil with the same numbers, is not taken for one of ours.
            "metadata[jackil_invoice]": ours,
            "payment_intent_data[description]": f"Invoice {invoice.name}",
            "expires_at": int(time.time()) + OPEN_FOR,
            "success_url": f"{back}?paid=1",
            "cancel_url": back,
        },
        key=own.stripe_secret_key,
    )
    url = session.get("url") if isinstance(session, dict) else None
    if not isinstance(url, str) or not url.startswith("https://"):
        raise StripeError("Stripe gave no page to pay on.")
    return url


# ---- the webhook


def is_signed(body, header, secret, now=None):
    """Whether Stripe signed *body* (bytes, as they came) with *secret* just now."""
    parts = [part.strip().partition("=") for part in header.split(",")]
    stamps = [value for name, _, value in parts if name == "t"]
    if not secret or len(stamps) != 1 or not (stamps[0].isascii() and stamps[0].isdecimal()):
        return False
    payload = stamps[0].encode() + b"." + body
    wanted = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest().encode()
    # There are two while a secret is being replaced.
    given = [value.encode() for name, _, value in parts if name == "v1"]
    if not any([hmac.compare_digest(wanted, one) for one in given]):
        return False
    # No longer number than a time has: int() of a huge one is slow.
    now = time.time() if now is None else now
    return len(stamps[0]) < 12 and abs(now - int(stamps[0])) <= TOLERANCE


def handle(event):
    """Write the payment down that *event* is about. True if there was a new one."""
    if not isinstance(event, dict) or event.get("type") not in PAID_EVENTS:
        return False
    try:
        session = event["data"]["object"]
        ours = (session.get("metadata") or {}).get("jackil_invoice")
        if not ours or session.get("payment_status") != "paid":
            return False
        paid_in = str(session["currency"]).upper()
        amount = major(int(session["amount_total"]), paid_in)
        paid_as = str(session.get("payment_intent") or session["id"])[:255]
    except (KeyError, TypeError, ValueError, AttributeError):
        logger.error("Stripe sent an event that could not be read")
        return False
    invoice = by_token(str(ours))
    if invoice is None or amount <= 0:
        return False
    if paid_in != settings.CRM_CURRENCY:
        # Somebody changed the setting while this one was being paid.
        logger.error("Stripe payment for invoice %s is in %s", invoice.pk, paid_in)
        return False
    with transaction.atomic():
        payment = receive(invoice, amount, external_id=paid_as, method="card", reference="Stripe")
        if payment:
            _tell(payment)
    return payment is not None


def _tell(payment):
    invoice, company = payment.invoice, payment.invoice.organization
    text = f"{company.name} paid {invoice.name} by card"
    if invoice.status == Invoice.VOID:
        text = f"{company.name} paid {invoice.name} by card, but it is void: pay it back in Stripe"
    elif invoice.balance < 0:
        text = f"{company.name} paid more than was open on {invoice.name}: pay the rest back"
    elif invoice.balance:
        text = f"{company.name} paid a part of {invoice.name} by card"
    owner = CompanyProfile.of(company).account_owner_id
    page = ("crm:invoice_detail", {"pk": invoice.pk})
    for person in team_of(company).filter(Q(role="admin") | Q(pk=owner), is_active=True):
        tell(person, text, "invoice", company, page, {"text": text, "invoice": invoice})
