"""Writing, sending, crediting and settling invoices."""

import base64
import logging
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.signing import BadSignature, Signer
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.accounts.models import User
from apps.inbox.models import Inbox
from apps.licensing import service as licensing
from apps.notifications.email import queue_mail, render_notice
from apps.tenancy.addresses import mailed_url
from apps.tenancy.models import Organization

from .accounting.queue import put_invoice, put_payment
from .models import (
    CompanyProfile,
    CrmSettings,
    Invoice,
    InvoiceLine,
    InvoiceReminder,
    Payment,
    days_list,
)
from .numbers import take
from .pdf import invoice_pdf

logger = logging.getLogger("jackil.crm")

COPIED = ("description", "quantity", "unit_price", "discount", "tax_rate")
#: The last day of each column of the aging table, and the open end.
BUCKETS = ((0, "Not due yet"), (30, "1–30 days"), (60, "31–60 days"), (90, "61–90 days"))
OLDEST = "Over 90 days"


def _locked(invoice, *statuses):
    fresh = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if fresh.status not in statuses:
        raise ValidationError(f"This invoice is {fresh.get_status_display().lower()} already.")
    return fresh


@transaction.atomic
def create(organization, lines, user, **data):
    """A new draft with *lines*."""
    profile = CompanyProfile.of(organization)
    terms = profile.payment_terms_days
    invoice = Invoice(organization=organization, created_by=user, terms_days=terms)
    invoice.contact = _billing_contact(organization)
    for name, value in data.items():
        setattr(invoice, name, value)
    invoice.save()
    _write(invoice, lines)
    return invoice


def _write(invoice, lines):
    for order, line in enumerate(lines):
        line.invoice, line.order = invoice, order
        line.save()
    invoice.subtotal = sum((line.net for line in lines), Decimal(0))
    invoice.tax = sum((line.tax for line in lines), Decimal(0))
    invoice.save()


@transaction.atomic
def save(invoice, lines):
    """Save a draft. A line with ``kept`` is that one of its lines, changed: it
    stays tied to the time it is for. Lines that are gone give theirs back."""
    _locked(invoice, Invoice.DRAFT)
    old = {line.pk: line for line in invoice.lines.all()}
    written = []
    for line in lines:
        kept = old.pop(getattr(line, "kept", None), None)
        if kept:
            for name in COPIED:
                setattr(kept, name, getattr(line, name))
        written.append(kept or line)
    invoice.lines.filter(pk__in=old).delete()
    _write(invoice, written)
    return invoice


@transaction.atomic
def delete(invoice):
    _locked(invoice, Invoice.DRAFT).delete()


@transaction.atomic
def issue(invoice, user=None):
    """Give a draft its number, date and PDF. It stays as it is from here on."""
    invoice = _locked(invoice, Invoice.DRAFT)
    if not invoice.lines.exists():
        raise ValidationError("Add at least one line first.")
    today = timezone.localdate()
    invoice.issue_date, invoice.sent_at = today, timezone.now()
    invoice.due_date = today + timedelta(days=invoice.terms_days)
    invoice.status = Invoice.SENT
    if invoice.credit_of_id:
        _use_credit(invoice, user)
    elif not invoice.total:
        invoice.status = Invoice.PAID
    # Last, so that a refused one never has the sequence locked.
    invoice.number = f"INV-{today.year}-{take(f'invoice-{today.year}'):04d}"
    invoice.pdf = invoice_pdf(invoice)
    invoice.save()
    put_invoice(invoice)
    return invoice


def _use_credit(credit, user):
    """Take a credit note off the invoice it is for."""
    original = _locked(credit.credit_of, Invoice.SENT, Invoice.PAID)
    used = original.payments.filter(method=Payment.CREDIT).aggregate(sum=Sum("amount"))["sum"]
    if credit.total <= 0 or credit.total > original.total - (used or 0):
        raise ValidationError("That is more than there is left to credit.")
    credit.status, credit.due_date = Invoice.PAID, credit.issue_date
    payment = Payment.objects.create(
        invoice=original,
        amount=credit.total,
        date=credit.issue_date,
        method=Payment.CREDIT,
        credit=credit,
        created_by=user,
    )
    put_payment(payment)
    _settle(original)


def _settle(invoice):
    """Add its payments up again. Call it with the invoice locked."""
    invoice.settled = invoice.payments.aggregate(sum=Sum("amount"))["sum"] or 0
    invoice.status = Invoice.PAID if invoice.balance <= 0 else Invoice.SENT
    invoice.save(update_fields=["settled", "status", "updated_at"])


@transaction.atomic
def pay(invoice, amount, *, user=None, **data):
    """Write down a payment. With more paid than owed it is a refund instead."""
    invoice = _locked(invoice, Invoice.SENT, Invoice.PAID)
    if invoice.credit_of_id or not invoice.balance:
        raise ValidationError("There is nothing to pay on this one.")
    if amount <= 0 or amount > abs(invoice.balance):
        raise ValidationError(f"Use an amount up to {abs(invoice.balance)}.")
    if invoice.balance < 0:
        amount = -amount
    payment = Payment.objects.create(invoice=invoice, amount=amount, created_by=user, **data)
    _settle(invoice)
    put_payment(payment)
    return payment


@transaction.atomic
def receive(invoice, amount, *, external_id, **data):
    """Write down money that a payment provider has taken. It came in whatever the
    invoice looks like by now, so nothing is refused. None if it was written down
    before: providers repeat themselves."""
    invoice = Invoice.objects.select_for_update().get(pk=invoice.pk)
    if Payment.objects.filter(external_id=external_id).exists():
        return None
    payment = Payment.objects.create(
        invoice=invoice, amount=amount, external_id=external_id, **data
    )
    if invoice.status != Invoice.VOID:
        _settle(invoice)
    put_payment(payment)
    return payment


@transaction.atomic
def unpay(payment):
    """Take back a payment that was written down by mistake."""
    invoice = _locked(payment.invoice, Invoice.SENT, Invoice.PAID)
    if payment.credit_id or payment.external_id:
        raise ValidationError("Only a payment that was written down by hand can be removed.")
    pk = payment.pk
    payment.delete()
    _settle(invoice)
    put_payment(payment, pk)


@transaction.atomic
def void(invoice, reason):
    """It keeps its number, and what was on it stays billed."""
    invoice = _locked(invoice, Invoice.SENT)
    if invoice.payments.exists():
        raise ValidationError("Something was paid on it. Write a credit note instead.")
    invoice.status, invoice.void_reason = Invoice.VOID, reason
    invoice.save(update_fields=["status", "void_reason", "updated_at"])
    put_invoice(invoice)
    return invoice


@transaction.atomic
def copy(invoice, user, **data):
    """The same lines as a new draft, tied to nothing."""
    lines = [
        InvoiceLine(**{name: getattr(line, name) for name in COPIED})
        for line in invoice.lines.all()
    ]
    kept = {"contact": invoice.contact, "terms_days": invoice.terms_days}
    return create(invoice.organization, lines, user, **kept, **data)


def credit(invoice, user):
    """A draft credit note over all of *invoice*."""
    if invoice.credit_of_id or invoice.status not in (Invoice.SENT, Invoice.PAID):
        raise ValidationError("Only an invoice that was sent can be credited.")
    return copy(invoice, user, credit_of=invoice)


# ---- to the client


def _billing_contact(organization):
    people = User.objects.filter(role="customer", organization=organization, is_active=True)
    chosen = people.filter(crm_contact__billing_contact=True)
    return (chosen or people.filter(crm_contact__primary=True)).order_by("pk").first()


def address(invoice):
    """Where it goes: to the company's billing address, or else its contact."""
    contact = invoice.contact
    own = CompanyProfile.of(invoice.organization).billing_email
    return own or (contact.email if contact and contact.is_active else "")


#: Signed, not stored: a reminder can repeat the link the invoice came with.
_signer = Signer(salt="crm.invoice", sep="~")


def token(invoice):
    return _signer.sign(invoice.pk)


def by_token(token):
    try:
        pk = _signer.unsign(token)
    except BadSignature:
        return None
    rows = Invoice.objects.exclude(status=Invoice.DRAFT)
    return rows.select_related("organization", "credit_of").filter(pk=pk).first()


@transaction.atomic
def send(invoice, user=None):
    """Email it with its PDF; a draft is issued first."""
    if not address(invoice):
        raise ValidationError("This company has no billing email and no contact with one.")
    if invoice.status == Invoice.DRAFT:
        invoice = issue(invoice, user)
    elif invoice.status == Invoice.VOID:
        raise ValidationError("This invoice is void.")
    _mail(invoice, "invoice_sent")
    return invoice


def _mail(invoice, template):
    ours = CrmSettings.get_solo()
    url = mailed_url(invoice.organization, "quotes:invoice", token=token(invoice))
    context = {"invoice": invoice, "ours": ours, "url": url}
    subject, body = render_notice(template, context)
    content = "base64:" + base64.b64encode(bytes(invoice.pdf)).decode()
    inbox = Inbox.get_default(Organization.default())
    if inbox is None:
        raise ValidationError("There is no inbox to send it from. Add one in Settings first.")
    row = queue_mail(
        inbox,
        address(invoice),
        subject,
        body,
        attachments=[[invoice.file_name, content, "application/pdf"]],
        private=True,
    )
    if row is None:
        raise ValidationError("The billing address is one of our own inboxes.")


def remind():
    """Email the clients whose invoices are late, once for each day in the settings.
    Returns how many."""
    if not licensing.has_feature("crm"):
        return 0
    steps = days_list(CrmSettings.get_solo().reminder_days)
    late = Invoice.objects.filter(status=Invoice.SENT, due_date__lt=timezone.localdate())
    sent = 0
    for pk in list(late.values_list("pk", flat=True)) if steps else ():
        try:
            sent += _remind(pk, steps)
        except Exception:
            # The others still have to hear.
            logger.exception("reminder for invoice %s failed", pk)
    return sent


@transaction.atomic
def _remind(pk, steps):
    invoice = Invoice.objects.select_for_update().get(pk=pk)
    passed = [days for days in steps if days <= invoice.days_late]
    told = set(invoice.reminders.values_list("days", flat=True))
    if not passed or passed[-1] in told or not address(invoice):
        return False
    # After a break only the last one goes out, not all of them on one day.
    InvoiceReminder.objects.bulk_create(
        InvoiceReminder(invoice=invoice, days=days) for days in passed if days not in told
    )
    _mail(invoice, "invoice_late")
    return True


def aging(invoices):
    """What companies owe by how late it is: ``(columns, rows, totals)``."""
    names = [name for _, name in BUCKETS] + [OLDEST]
    # company -> what it owes in each of the columns
    owed = defaultdict(lambda: [Decimal(0)] * len(names))
    for invoice in invoices.filter(status=Invoice.SENT).select_related("organization").defer("pdf"):
        late = [index for index, (days, _) in enumerate(BUCKETS) if invoice.days_late <= days]
        owed[invoice.organization][late[0] if late else len(BUCKETS)] += invoice.balance
    rows = [
        {"company": company, "amounts": amounts, "total": sum(amounts)}
        for company, amounts in sorted(owed.items(), key=lambda item: item[0].name.casefold())
    ]
    totals = [sum(column) for column in zip(*owed.values(), strict=True)] or [Decimal(0)] * 5
    return names, rows, [*totals, sum(totals)]
