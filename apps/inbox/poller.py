"""Poll inbound mail over IMAP and thread it onto tickets.

Each message is handled on its own: ``ingest_email`` writes it in one
transaction, and an error is recorded against that message (``InboundFailure``,
keyed by a hash of its bytes) without stopping the rest. A message that fails on
``MAIL_FAILURE_LIMIT`` polls is moved to ``MAIL_FAILED_FOLDER`` and admins are
notified. Messages are addressed by UID, never by sequence number, so moving
one cannot shift which message the next command reaches. Bodies are fetched
with BODY.PEEK[] and flagged \\Seen only once imported.
"""

import hashlib
import imaplib
import re
import ssl
import uuid
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from apps.inbox import oauth
from apps.inbox.ingest import ingest_email
from apps.inbox.models import InboundFailure, Inbox

# Failure records for mail that has since vanished (deleted by hand, say).
FAILURE_RETENTION = timedelta(days=30)
_LIST_DELIMITER_RE = re.compile(rb'\([^)]*\)\s+"((?:[^"\\]|\\.)*)"')


def poll_inboxes(out=None, inbox_id=None, force=False):
    """Poll every active inbox with IMAP set up. Returns how many messages were imported."""
    inboxes = Inbox.objects.filter(active=True).filter(
        ~Q(imap_host="") | Q(auth_method__in=oauth.PROVIDERS)
    )
    if inbox_id:
        inboxes = inboxes.filter(pk=inbox_id)
    return sum(poll_one(inbox, out=out, force=force) for inbox in inboxes)


def poll_one(inbox, out=None, force=False):
    """Poll one inbox under its lock. Returns how many messages it imported."""
    token = uuid.uuid4().hex
    if not inbox.try_lock(token) and not force:
        _say(out, f"{inbox.email_address}: skipped, another poll is running")
        return 0
    imported = 0
    try:
        imported, failed, filed = _poll(inbox)
        status = f"ok: {imported} message(s)"
        if failed:
            status += f"; {failed} could not be imported"
        if filed:
            status += f"; {filed} moved to {settings.MAIL_FAILED_FOLDER}"
    except Exception as exc:  # noqa: BLE001 - one inbox must not stop the others
        status = f"error: {exc}"
    finally:
        inbox.release_lock(token)
    now = timezone.now()
    Inbox.objects.filter(pk=inbox.pk).update(last_polled_at=now, last_poll_status=status[:255])
    InboundFailure.objects.filter(inbox=inbox, last_failed_at__lt=now - FAILURE_RETENTION).delete()
    _say(out, f"{inbox.email_address}: {status}")
    return imported


def connect(inbox):
    # Without a context of ours, imaplib takes any certificate from anybody.
    if inbox.oauth_provider:
        trusted = ssl.create_default_context()
        return imaplib.IMAP4_SSL(*inbox.oauth_provider.imap_server, ssl_context=trusted)
    if not inbox.imap_use_ssl:
        return imaplib.IMAP4(inbox.imap_host, inbox.imap_port)
    context = ssl.create_default_context()
    if not settings.IMAP_VERIFY_CERTIFICATES:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return imaplib.IMAP4_SSL(inbox.imap_host, inbox.imap_port, ssl_context=context)


def _sign_in(conn, inbox, token):
    if token is None:
        conn.login(inbox.mailbox, inbox.imap_password)
        return

    def respond(challenge):
        # The first challenge is empty and wants the token. Another one means
        # the server refused it: stop, rather than send it again.
        return None if challenge else oauth.xoauth2_string(inbox.mailbox, token).encode()

    conn.authenticate("XOAUTH2", respond)


def _poll(inbox):
    # Fetched before connecting, so a dead token leaves no connection open.
    token = oauth.access_token(inbox, oauth.IMAP) if inbox.oauth_provider else None
    conn = connect(inbox)
    try:
        _sign_in(conn, inbox, token)
        typ, data = conn.select(quote_mailbox(inbox.imap_folder))
        if typ != "OK":
            raise imaplib.IMAP4.error(f"cannot open folder {inbox.imap_folder}: {data}")
        typ, data = conn.uid("SEARCH", None, "UNSEEN")
        uids = data[0].split() if typ == "OK" and data and data[0] else []
        imported = failed = filed = 0
        for uid in uids:
            raw = fetch_raw(conn, uid)
            if raw is None:
                continue
            try:
                ingest_email(raw, inbox=inbox)
            except Exception as exc:  # noqa: BLE001 - one bad message must not stop the rest
                failed += 1
                if record_failure(inbox, raw, exc) >= settings.MAIL_FAILURE_LIMIT:
                    if file_failed(conn, uid):
                        filed += 1
                        give_up(inbox, raw, exc)
                continue
            conn.uid("STORE", uid, "+FLAGS", "(\\Seen)")
            InboundFailure.objects.filter(inbox=inbox, digest=digest_of(raw)).delete()
            imported += 1
        return imported, failed, filed
    finally:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001 - the poll's outcome is already decided
            pass


def fetch_raw(conn, uid):
    """The message's bytes, without setting \\Seen; None if it has gone."""
    typ, data = conn.uid("FETCH", uid, "(BODY.PEEK[])")
    if typ != "OK" or not data:
        return None
    for item in data:
        if isinstance(item, tuple) and len(item) == 2:
            return item[1]
    return None


def digest_of(raw):
    return hashlib.sha256(raw).hexdigest()


def record_failure(inbox, raw, exc):
    """Count one failed attempt at this message. Returns its attempt total."""
    failure, _ = InboundFailure.objects.get_or_create(inbox=inbox, digest=digest_of(raw))
    failure.attempts += 1
    failure.last_error = f"{type(exc).__name__}: {exc}"[:2000]
    failure.last_failed_at = timezone.now()
    failure.save(update_fields=["attempts", "last_error", "last_failed_at"])
    return failure.attempts


def failed_folder(conn):
    """MAIL_FAILED_FOLDER with "/" replaced by the server's hierarchy separator."""
    name = settings.MAIL_FAILED_FOLDER
    try:
        typ, data = conn.list('""', '""')
        match = _LIST_DELIMITER_RE.search(data[0]) if typ == "OK" and data and data[0] else None
    except Exception:  # noqa: BLE001 - fall back to the name as configured
        match = None
    if match:
        delimiter = match.group(1).decode(errors="replace").replace("\\", "")
        if delimiter and delimiter != "/":
            name = name.replace("/", delimiter)
    return name


def file_failed(conn, uid):
    """Move one message to the failed folder. True once it is out of the queue.

    UID MOVE when the server has it. Otherwise UID COPY, then flag the original
    \\Seen and \\Deleted so later polls skip it. It is not expunged: a plain
    EXPUNGE would also remove anything else flagged \\Deleted in the folder,
    and UID EXPUNGE needs UIDPLUS, so it is used only when the server offers it.
    """
    dest = quote_mailbox(failed_folder(conn))
    conn.create(dest)  # NO when it already exists, which is fine
    capabilities = {c.upper() for c in getattr(conn, "capabilities", ())}
    if "MOVE" in capabilities:
        return conn.uid("MOVE", uid, dest)[0] == "OK"
    if conn.uid("COPY", uid, dest)[0] != "OK":
        return False
    if conn.uid("STORE", uid, "+FLAGS", "(\\Seen \\Deleted)")[0] != "OK":
        return False
    if "UIDPLUS" in capabilities:
        conn.uid("EXPUNGE", uid)
    return True


def give_up(inbox, raw, exc):
    """Notify the organization's active admins that a message was moved aside, and drop its record."""
    from apps.notifications.service import notify
    from apps.tenancy.access import staff_of

    verb = (
        f"Inbound mail to {inbox.email_address} could not be imported and was moved "
        f"to {settings.MAIL_FAILED_FOLDER}: {type(exc).__name__}"
    )[:255]
    for admin in staff_of(inbox.organization).filter(role="admin", is_active=True):
        notify(admin, verb)
    InboundFailure.objects.filter(inbox=inbox, digest=digest_of(raw)).delete()


def quote_mailbox(name):
    """An IMAP quoted string: imaplib sends mailbox names exactly as given."""
    return '"' + str(name).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _say(out, line):
    if out is not None:
        out.write(line)
