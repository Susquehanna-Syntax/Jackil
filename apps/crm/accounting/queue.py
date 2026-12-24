"""Writing down what has to go to the books. Nothing is sent from here, so an
accounting service that is away never holds up an invoice."""

from django.utils import timezone

from ..models import AccountingConnection, Invoice, Payment, SyncedRow


def _open():
    connection = AccountingConnection.current()
    return connection if connection and connection.since else None


def _put(connection, kind, pk, organization, name):
    now = timezone.now()
    row, _ = SyncedRow.objects.get_or_create(
        connection=connection,
        kind=kind,
        object_id=pk,
        defaults={"organization": organization, "name": name[:200]},
    )
    again([row.pk], now)
    return row


def again(pks, now=None):
    """Have a go at these rows from the start."""
    now = now or timezone.now()
    SyncedRow.objects.filter(pk__in=pks).update(
        state=SyncedRow.WAITING, note="", attempts=0, next_attempt=now, queued_at=now
    )


def put_invoice(invoice):
    """After it got its number, and after it was voided."""
    connection = _open()
    if connection and invoice.issue_date >= connection.since:
        _put(connection, SyncedRow.INVOICE, invoice.pk, invoice.organization, invoice.number)


def put_payment(payment, pk=None):
    """After it was written down or, with the *pk* it had, removed. Payments for an
    invoice that is not ours to send are not ours to send either."""
    connection, invoice = _open(), payment.invoice
    if connection and _has(connection, SyncedRow.INVOICE, invoice.pk):
        name = f"{payment.amount:.2f} for {invoice.number}"
        _put(connection, SyncedRow.PAYMENT, pk or payment.pk, invoice.organization, name)


def put_company(organization):
    """After its billing details changed. A company goes there with its first invoice,
    so one that is not there yet is left out."""
    connection = _open()
    if connection and _has(connection, SyncedRow.COMPANY, organization.pk):
        _put(connection, SyncedRow.COMPANY, organization.pk, organization, organization.name)


def _has(connection, kind, pk):
    return connection.rows.filter(kind=kind, object_id=pk).exists()


def catch_up(connection):
    """Queue everything that is not there yet: after the settings changed, and for
    what happened while we were disconnected."""
    rows = connection.rows.exclude(state=SyncedRow.DONE)
    again(rows.values_list("pk", flat=True))
    known = connection.rows.values_list("object_id", flat=True)
    issued = Invoice.objects.exclude(status=Invoice.DRAFT).filter(issue_date__gte=connection.since)
    issued = issued.select_related("organization").defer("pdf").order_by("pk")
    invoices = known.filter(kind=SyncedRow.INVOICE)
    # One that was voided since is known, but may still be open over there.
    for invoice in issued.exclude(pk__in=invoices) | issued.filter(status=Invoice.VOID):
        put_invoice(invoice)
    payments = Payment.objects.filter(invoice__in=invoices.all())
    sent = known.filter(kind=SyncedRow.PAYMENT)
    for payment in payments.exclude(pk__in=sent).select_related("invoice__organization"):
        put_payment(payment)
    here = Payment.objects.values_list("pk", flat=True)
    gone = connection.rows.filter(kind=SyncedRow.PAYMENT).exclude(remote_id="")
    again(gone.exclude(object_id__in=here).values_list("pk", flat=True))
