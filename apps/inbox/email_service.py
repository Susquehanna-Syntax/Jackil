import base64
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta
from email.utils import make_msgid

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from apps.tenancy.addresses import mailed_url
from apps.tickets.models import TicketMessage
from apps.tickets.recipients import join_addresses, split_addresses

from . import oauth
from .models import SMTP_TIMEOUT, Inbox, OutboundEmail

GRAPH_API = "https://graph.microsoft.com/v1.0"

# Seconds: 1, 5, 30, 120 and 720 minutes, one entry per retry; after the last
# delay the row goes dead.
RETRY_DELAYS = (60, 300, 1800, 7200, 43200)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1


def recipient_for(ticket):
    """Best email address to reach the ticket requester, or ''."""
    if ticket.requester_email:
        return ticket.requester_email
    if ticket.created_by and ticket.created_by.email:
        return ticket.created_by.email
    return ""


def inbox_for(ticket):
    """The inbox mail about this ticket leaves from: the one it came in on, or
    its organization's default when it has none or that one is switched off. Never
    another organization's."""
    inbox = ticket.inbox
    if inbox is not None and inbox.active and inbox.organization_id == ticket.organization_id:
        return inbox
    return Inbox.get_default(ticket.organization)


def is_own_inbox(address):
    """Whether an address, plus-tag aside, is one Jackil itself reads. Mail
    sent there would come straight back in as a ticket reply."""
    local, _, domain = (address or "").strip().partition("@")
    return Inbox.objects.filter(email_address__iexact=f"{local.split('+')[0]}@{domain}").exists()


_BASE64_ATTACHMENT_PREFIX = "base64:"

#: Graph takes requests up to 4 MB. A file in one is base64 inside base64, 1.8 times its size.
GRAPH_ATTACHMENT_BUDGET = 2 * 1024 * 1024

MIME_TYPE = re.compile(r"[\w!#$&^.+-]+/[\w!#$&^.+-]+", re.ASCII)


def _encode_attachment(content):
    if isinstance(content, str):
        content = content.encode("utf-8")
    return _BASE64_ATTACHMENT_PREFIX + base64.b64encode(content).decode("ascii")


def _attach_reply_files(message, inbox, email):
    """Attach the files of a staff reply, in upload order, as far as the budget
    goes. Returns the names of the others."""
    if message.kind not in ("reply", "outgoing_email"):
        return []
    left = settings.OUTBOUND_ATTACHMENT_BUDGET
    if inbox.uses_microsoft:
        left = min(left, GRAPH_ATTACHMENT_BUDGET)
    too_large = []
    for attachment in message.attachments.order_by("created_at", "pk"):
        size = attachment.file.size
        if size > left:
            too_large.append(attachment.original_name)
            continue
        left -= size
        # The type comes from the uploader's browser. A malformed one would fail
        # every attempt to send the reply.
        mimetype = attachment.content_type
        if not MIME_TYPE.fullmatch(mimetype):
            mimetype = "application/octet-stream"
        with attachment.file.open("rb") as file:
            email.attach(attachment.original_name, file.read(), mimetype)
    return too_large


def _build_message(message, inbox, to_addr):
    """Compose the reply: threading headers, signature and Message-ID. Opens
    no connection; the outbox worker is the only thing that sends."""
    ticket = message.ticket
    # A title taken from an email can carry a line break, which no header may.
    subject = " ".join(f"[{ticket.display_key}] {ticket.title}".split())
    # Thread onto the most recent inbound email if present.
    last_in = (
        ticket.messages.filter(kind="incoming_email")
        .exclude(message_id="")
        .order_by("-created_at")
        .first()
    )
    headers = {"Reply-To": inbox.reply_to_address(ticket)}
    if last_in and last_in.message_id:
        headers["In-Reply-To"] = last_in.message_id
        headers["References"] = last_in.message_id
    # Chosen once, at enqueue, so every retry carries the same Message-ID.
    _, _, domain = inbox.email_address.partition("@")
    headers["Message-ID"] = make_msgid(domain=domain or None)

    email = EmailMultiAlternatives(
        subject=subject,
        body=message.body,
        from_email=f"{inbox.name} <{inbox.email_address}>",
        to=[to_addr],
        cc=[a for a in split_addresses(ticket.cc) if a != to_addr.lower() and not is_own_inbox(a)],
        bcc=[a for a in split_addresses(message.bcc) if not is_own_inbox(a)],
        headers=headers,
    )
    too_large = _attach_reply_files(message, inbox, email)
    url = mailed_url(ticket.organization, "tickets:ticket_detail", pk=ticket.pk)
    if too_large:
        email.body += "\n\nToo large to attach. Sign in to download:\n" + "\n".join(
            f"{name}: {url}" for name in too_large
        )
    if inbox.signature:
        email.body = f"{email.body}\n\n--\n{inbox.signature}"
    context = {
        "ticket": ticket,
        "body": message.body,
        "too_large": too_large,
        "signature": inbox.signature,
        "ticket_url": url,
        # Without an account there is nothing for them to open.
        "signs_in": ticket.created_by_id is not None,
    }
    html = render_to_string("inbox/email/reply.html", context)
    email.attach_alternative(html, "text/html")
    return email


def _email_for_row(row):
    """The composed email an outbox row stands for, on its inbox connection."""
    email = EmailMultiAlternatives(
        subject=row.subject,
        body=row.body,
        from_email=f"{row.inbox.name} <{row.inbox.email_address}>",
        to=[row.to_addr],
        cc=row.cc,
        bcc=row.bcc,
        headers=row.headers,
        connection=row.inbox.get_connection(),
    )
    if row.html_body:
        email.attach_alternative(row.html_body, "text/html")
    for name, content, mimetype in row.attachments:
        # Binary reply attachments are prefixed when stored as JSON. Scheduled
        # reports continue to use plain text attachment content.
        if isinstance(content, str) and content.startswith(_BASE64_ATTACHMENT_PREFIX):
            content = base64.b64decode(content[len(_BASE64_ATTACHMENT_PREFIX) :])
        email.attach(name, content, mimetype)
    return email


class GraphSendError(Exception):
    """Microsoft refused an email. Carries its error code only: the text beside
    it can quote the request."""


def post_mime(url, token, mime):
    """POST a whole email to Graph and return ``(status, parsed body)``."""
    request = urllib.request.Request(
        url,
        data=base64.b64encode(mime),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=SMTP_TIMEOUT) as response:
            return response.status, oauth.parse_json_body(response)
    except urllib.error.HTTPError as exc:
        return exc.code, oauth.parse_json_body(exc)
    except (OSError, ValueError):
        raise GraphSendError("graph_unreachable") from None


def _send_with_graph(inbox, email):
    """Send as the inbox's mailbox through Microsoft Graph.

    The email goes as MIME: Graph's JSON format takes no header that does not
    start with "x-", so In-Reply-To and References could not be set."""
    sender = "me"
    if inbox.oauth_account and inbox.oauth_account.casefold() != inbox.mailbox.casefold():
        # A shared mailbox: "me" would send as the person who connected it.
        sender = f"users/{urllib.parse.quote(inbox.mailbox, safe='@')}"
    mime = email.message()
    if email.bcc:
        # Django leaves these out, for SMTP names them beside the email. Graph
        # has only the headers to go by, and Exchange removes this one.
        mime["Bcc"] = ", ".join(email.bcc)
    status, payload = post_mime(
        f"{GRAPH_API}/{sender}/sendMail",
        oauth.access_token(inbox, oauth.GRAPH),
        mime.as_bytes(linesep="\r\n"),
    )
    if status >= 400:
        error = payload.get("error")
        code = error.get("code") if isinstance(error, dict) else error
        raise GraphSendError(str(code or f"graph_http_{status}"))


def _finish(row, status, email_status):
    """Record a final outcome on the row and its ticket message. Written as
    updates: the ticket may have been deleted while the email was going out."""
    row.status = status
    gone = {"body": "", "html_body": ""} if row.private else {}
    OutboundEmail.objects.filter(pk=row.pk).update(
        status=status, last_error=row.last_error, sent_at=row.sent_at, attachments=[], **gone
    )
    if row.message_id is not None:
        TicketMessage.objects.filter(pk=row.message_id).update(email_status=email_status)


def _claim(row, now):
    """Take a queued row for this worker, or return False if another one has
    it. The claim counts the attempt and books the next one up front, so a
    worker that dies mid-send neither blocks the row nor resends it at once."""
    delay = RETRY_DELAYS[min(row.attempts, len(RETRY_DELAYS) - 1)]
    next_attempt_at = now + timedelta(seconds=delay)
    taken = OutboundEmail.objects.filter(pk=row.pk, status="queued", attempts=row.attempts).update(
        attempts=row.attempts + 1, next_attempt_at=next_attempt_at
    )
    if taken:
        row.attempts += 1
        row.next_attempt_at = next_attempt_at
    return bool(taken)


def send_ticket_reply(message):
    """Queue a public reply to the ticket requester for delivery by
    process_outbox. Sets email metadata + email_status='queued' on the
    message. Returns True if queued, False if skipped (no inbox, no
    recipient, or the recipient is one of our own inboxes). Never opens an SMTP connection."""
    ticket = message.ticket
    inbox = inbox_for(ticket)
    to_addr = recipient_for(ticket)
    if inbox is None or not to_addr or is_own_inbox(to_addr):
        return False

    email = _build_message(message, inbox, to_addr)
    message.from_email = inbox.email_address
    message.to_email = to_addr
    message.cc = join_addresses(email.cc)
    message.message_id = email.extra_headers["Message-ID"]
    message.email_status = "queued"
    # Both writes or neither: a message marked queued with no row would sit
    # unsent forever, since only outbox rows are ever delivered.
    with transaction.atomic():
        message.save(update_fields=["from_email", "to_email", "cc", "message_id", "email_status"])
        OutboundEmail.objects.create(
            message=message,
            inbox=inbox,
            to_addr=to_addr,
            cc=email.cc,
            bcc=email.bcc,
            subject=email.subject[:255],
            body=email.body,
            html_body=email.alternatives[0][0],
            headers=email.extra_headers,
            attachments=[
                [name, _encode_attachment(content), mimetype]
                for name, content, mimetype in email.attachments
            ],
            status="queued",
            next_attempt_at=timezone.now(),
        )
    return True


def deliver_outbound(row, now=None):
    """Send one due outbox row. Retries with backoff while attempts remain,
    then marks the row dead and the message failed. Delivery errors are
    recorded, not raised; returns True only when the message went out, and
    None when another worker already has the row."""
    now = now or timezone.now()
    if not _claim(row, now):
        return None
    if row.inbox is None:
        row.last_error = "The inbox this was to be sent from was deleted."
        _finish(row, "dead", "failed")
        return False
    try:
        email = _email_for_row(row)
        if row.inbox.uses_microsoft:
            _send_with_graph(row.inbox, email)
        else:
            email.send()
    except Exception as exc:
        row.last_error = str(exc)[:255]
        if row.attempts < MAX_ATTEMPTS:
            OutboundEmail.objects.filter(pk=row.pk).update(last_error=row.last_error)
        else:
            _finish(row, "dead", "failed")
        return False
    row.sent_at = now
    _finish(row, "sent", "sent")
    return True


def process_due(limit=50, now=None):
    """Deliver queued outbox rows that are due, oldest first. Returns
    {"sent": n, "retried": n, "dead": n}."""
    started = now or timezone.now()
    rows = (
        OutboundEmail.objects.filter(status="queued", next_attempt_at__lte=started)
        .select_related("inbox")
        .order_by("next_attempt_at")[:limit]
    )
    counts = {"sent": 0, "retried": 0, "dead": 0}
    for row in rows:
        sent = deliver_outbound(row, now=now)
        if sent is None:
            continue
        if sent:
            counts["sent"] += 1
        elif row.status == "dead":
            counts["dead"] += 1
        else:
            counts["retried"] += 1
    return counts
