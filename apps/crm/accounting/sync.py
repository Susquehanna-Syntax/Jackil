"""Sending what is queued to the books, from the scheduler."""

import logging
import time
import uuid
from datetime import timedelta

from django.db.models import Case, IntegerField, Q, Value, When
from django.urls import reverse
from django.utils import timezone

from apps.licensing import service as licensing
from apps.notifications.service import notify
from apps.tenancy.access import staff_of
from apps.tenancy.models import Organization

from ..models import AccountingConnection, CompanyProfile, Invoice, Payment, SyncedRow
from . import client_for
from .client import Later, Refused, SignInLost

logger = logging.getLogger("jackil.crm")

#: After this many tries without an answer somebody has to look at it: two days.
MAX_ATTEMPTS = 14
LONGEST_WAIT = timedelta(hours=6)
#: How long one run goes on, and how long it keeps others out if it dies.
RUN_SECONDS = 300
LEASE = timedelta(minutes=15)
#: An invoice needs its company there, and a payment its invoice.
ORDER = Case(
    When(kind=SyncedRow.COMPANY, then=Value(0)),
    When(kind=SyncedRow.INVOICE, then=Value(1)),
    default=Value(2),
    output_field=IntegerField(),
)


class Waiting(Exception):
    """Something else has to be there first."""


def run():
    """Send what is due. Returns how many rows were sent."""
    connection = AccountingConnection.current()
    if not licensing.has_feature("crm") or not connection or not connection.since:
        return 0
    if connection.problem:
        return 0
    now = timezone.now()
    ours, lease = AccountingConnection.objects.filter(pk=connection.pk), now + LEASE
    free = ours.filter(Q(busy_until=None) | Q(busy_until__lt=now))
    if not free.update(busy_until=lease):
        return 0
    try:
        return _send(connection)
    finally:
        ours.filter(busy_until=lease).update(busy_until=None)


def _send(connection):
    client, sent, failed, start = client_for(connection), 0, 0, time.monotonic()
    due = connection.rows.filter(state=SyncedRow.WAITING, next_attempt__lte=timezone.now())
    for pk in list(due.order_by(ORDER, "object_id").values_list("pk", flat=True)):
        # Somebody may have disconnected it since.
        still = AccountingConnection.objects.filter(pk=connection.pk, active=True, problem="")
        if time.monotonic() - start > RUN_SECONDS or not still.exists():
            break
        row = SyncedRow.objects.select_related("organization").get(pk=pk)
        try:
            note = HANDLERS[row.kind](client, row)
        except Waiting as exc:
            _finish(row, next_attempt=timezone.now() + timedelta(hours=1), note=str(exc))
        except Refused as exc:
            # A new key: this one now stands for the answer "no".
            failed += _finish(row, state=SyncedRow.FAILED, note=str(exc)[:400], key=uuid.uuid4())
        except Later as exc:
            failed += _retry(row, str(exc))
            break  # the next one would not get through either
        except SignInLost:
            _lost(connection, client)
            break
        except Exception:
            logger.exception("%s was not sent to %s", row, client.name)
            text = "Something went wrong here. The log of the scheduler says what."
            failed += _finish(row, state=SyncedRow.FAILED, note=text)
        else:
            sent += _finish(row, state=SyncedRow.DONE, note=note[:400], attempts=0)
    if failed:
        things = "One thing was" if failed == 1 else f"{failed} things were"
        _tell(f"{things} not sent to {client.name}", "crm:accounting_log")
    return sent


def _finish(row, **values):
    """Write down how it went, unless it was queued again meanwhile: then it stays due."""
    rows = SyncedRow.objects.filter(pk=row.pk, queued_at=row.queued_at)
    return rows.update(**values, updated_at=timezone.now())


def _retry(row, text):
    attempts = row.attempts + 1
    if attempts >= MAX_ATTEMPTS:
        return _finish(row, state=SyncedRow.FAILED, note=text, attempts=attempts)
    wait = min(timedelta(minutes=2**attempts), LONGEST_WAIT)
    _finish(row, attempts=attempts, next_attempt=timezone.now() + wait, note=text)
    return 0


def _lost(connection, client):
    text = f"{client.name} does not accept the sign-in any more. Connect it again."
    rows = AccountingConnection.objects.filter(pk=connection.pk, active=True, problem="")
    if rows.update(problem=text):
        _tell(text, "crm:accounting")


def _tell(text, page):
    home = Organization.default()
    admins = staff_of(home).filter(role="admin", is_active=True)
    notify(admins, text, organization=home, link=reverse(page))


# ---- what each kind takes


def _keep(row, remote_id):
    """At once: from here on it must not be made again."""
    row.remote_id = remote_id
    SyncedRow.objects.filter(pk=row.pk).update(remote_id=remote_id)


def _company(client, row):
    company = row.organization
    profile = CompanyProfile.of(company)
    if row.remote_id:
        client.update_customer(row.remote_id, company, profile)
        return ""
    found = client.find_customer(company)
    _keep(row, found or client.create_customer(company, profile, str(row.key)))
    return f"Was in {client.name} already." if found else ""


def _company_id(client, row):
    """The remote id of the company of *row*, which goes there now if it has to."""
    company, _ = SyncedRow.objects.get_or_create(
        connection_id=row.connection_id,
        kind=SyncedRow.COMPANY,
        object_id=row.organization_id,
        defaults={"organization": row.organization, "name": row.organization.name[:200]},
    )
    if not company.remote_id:
        note = _company(client, company)
        _finish(company, state=SyncedRow.DONE, note=note, attempts=0)
    return company.remote_id


def _invoice(client, row):
    invoice = Invoice.objects.defer("pdf").get(pk=row.object_id)
    # The last try may have worked without us hearing of it.
    remote_id = row.remote_id or client.find_invoice(invoice)
    if remote_id and not row.remote_id:
        _keep(row, remote_id)
    note = ""
    if invoice.status == Invoice.VOID:
        if remote_id:
            client.void_invoice(remote_id)
        return "Void."
    if not remote_id:
        customer = _company_id(client, row)
        remote_id, total = client.create_invoice(invoice, customer, str(row.key))
        _keep(row, remote_id)
        if total != invoice.total:
            note = f"The total is {total} in {client.name} and {invoice.total} here: check the tax."
    payments = Payment.objects.filter(Q(invoice=invoice) | Q(credit=invoice))
    row.connection.rows.filter(
        kind=SyncedRow.PAYMENT, state=SyncedRow.WAITING, object_id__in=payments.values("pk")
    ).update(next_attempt=timezone.now())
    return note


def _payment(client, row):
    payment = Payment.objects.select_related("invoice", "credit").filter(pk=row.object_id).first()
    if payment is None:
        if row.remote_id:
            client.delete_payment(row.remote_id)
            _keep(row, "")
        elif row.attempts:
            return f"Removed here. Check that it is not in {client.name}."
        return "Removed."
    if row.remote_id:
        return ""
    if payment.amount < 0:
        raise Refused(f"A refund has to be written down in {client.name} by hand.")
    if payment.invoice.status == Invoice.VOID:
        raise Refused(
            f"The invoice is void. If the money stays, write it down in {client.name} by hand."
        )
    there = dict(
        row.connection.rows.filter(
            kind=SyncedRow.INVOICE, object_id__in=[payment.invoice_id, payment.credit_id or 0]
        ).values_list("object_id", "remote_id")
    )
    for invoice in filter(None, (payment.invoice, payment.credit)):
        if not there.get(invoice.pk):
            raise Waiting(f"Waits for {invoice.number}.")
    remote_id, note = client.send_payment(
        payment, there[payment.invoice_id], there.get(payment.credit_id), str(row.key)
    )
    _keep(row, remote_id)
    return note


HANDLERS = {
    SyncedRow.COMPANY: _company,
    SyncedRow.INVOICE: _invoice,
    SyncedRow.PAYMENT: _payment,
}
