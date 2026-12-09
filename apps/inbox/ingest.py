import hashlib
import re
from email import message_from_bytes
from email.policy import default as default_policy
from email.utils import parseaddr

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

# Mail with no Message-ID header is deduped by a hash of its raw bytes, stored
# in TicketMessage.message_id so the existing lookup covers both. A real
# Message-ID is <...>, so the prefix cannot collide with one.
HASH_PREFIX = "sha256:"

# support+t-<reply_token>@domain: the address replies are sent to.
REPLY_TOKEN_RE = re.compile(r"\+t-([0-9a-f]{16})@", re.IGNORECASE)
# Older formats that name the ticket by its pk. Guessable, so mail using them
# is only threaded when it comes from someone already on the ticket.
PLUS_TOKEN_RE = re.compile(r"\+(\d+)@")
SUBJECT_TOKEN_RE = re.compile(r"\[#(\d+)\]")
MESSAGE_ID_RE = re.compile(r"<[^<>\s]+>")
# Headers that mark mail no human wrote (RFC 3834, plus the common
# non-standard ones). Answering such mail is how two help desks end up
# auto-replying to each other forever.
AUTO_SUBMITTED_NONE = frozenset({"", "no"})
BULK_PRECEDENCE = frozenset({"bulk", "junk", "list"})
# Local parts of bounce and autosender mailboxes. Each must match the whole
# local part (an optional "+tag" aside), so "postmaster-general@" or
# "noreply-but-real@" still open tickets.
DAEMON_LOCAL_RE = re.compile(
    r"^(?:"
    r"mailer[-.]?daemon|maildaemon|postmaster"
    r"|no[-.]?reply|do[-.]?not[-.]?reply"
    r"|bounces?"
    r"|owner-[^@]+|[^@]+-request"  # mailing-list envelope senders
    r")(?:\+[^@]*)?$",
    re.IGNORECASE,
)


def _daemon_sender(addr):
    """Whether *addr* is a bounce or autosender mailbox."""
    local = (addr or "").rsplit("@", 1)[0].strip().rstrip(".")
    return bool(local) and bool(DAEMON_LOCAL_RE.match(local))


def parse_email(raw_bytes):
    msg = message_from_bytes(raw_bytes, policy=default_policy)
    from_name, from_addr = parseaddr(msg.get("From", ""))
    to_headers = " ".join(
        filter(None, [msg.get("To", ""), msg.get("Cc", ""), msg.get("Delivered-To", "")])
    )
    # Prefer the plain-text body; fall back to stripped HTML.
    body = ""
    try:
        part = msg.get_body(preferencelist=("plain",))
        if part is not None:
            body = part.get_content()
        else:
            html_part = msg.get_body(preferencelist=("html",))
            if html_part is not None:
                body = re.sub(r"<[^>]+>", "", html_part.get_content())
    except Exception:
        body = ""
    attachments = []
    for att in msg.iter_attachments():
        filename = att.get_filename()
        if not filename:
            continue
        payload = att.get_content()
        if isinstance(payload, str):
            payload = payload.encode("utf-8", "replace")
        attachments.append(
            {
                "filename": filename,
                "content_type": att.get_content_type(),
                "content": payload,
            }
        )
    mid = (msg.get("Message-ID") or "").strip()
    return {
        "from_name": from_name,
        "from_addr": from_addr.lower(),
        "to_headers": to_headers,
        "subject": msg.get("Subject", "") or "",
        "message_id": mid or HASH_PREFIX + hashlib.sha256(raw_bytes).hexdigest(),
        "in_reply_to": (msg.get("In-Reply-To", "") or "").strip(),
        "references": (msg.get("References", "") or "").strip(),
        "body": (body or "").strip(),
        "attachments": attachments,
        "auto_submitted": (msg.get("Auto-Submitted", "") or "").strip(),
        "precedence": (msg.get("Precedence", "") or "").strip(),
        "x_autoreply": (msg.get("X-Autoreply", "") or "").strip(),
        # "<>" is the null sender every bounce carries (RFC 5321 §4.5.5).
        "return_path": (msg.get("Return-Path", "") or "").strip(),
    }


def _is_participant(ticket, addr):
    """Whether *addr* is already on *ticket*: the requester, the creator, or
    someone whose mail was threaded onto it before."""
    addr = (addr or "").lower()
    if not addr:
        return False
    if addr == (ticket.requester_email or "").lower():
        return True
    if ticket.created_by and addr == (ticket.created_by.email or "").lower():
        return True
    return ticket.messages.filter(kind="incoming_email", from_email__iexact=addr).exists()


def find_ticket(parsed):
    """The ticket this email replies to, or None to open a new one.

    In order of trust:
    1. The reply token in the address (support+t-<token>@). Unguessable, so
       whoever holds it was sent the thread: anyone on CC can reply.
    2. In-Reply-To / References naming a message Jackil sent. Message-IDs are
       random and only reach people who got the email.
    3. The old pk formats (support+<id>@, "[#<id>]" in the subject), honoured
       only when the sender is already on that ticket. Anyone else's mail
       opens a new ticket instead of posting a public reply on someone
       else's.
    """
    from apps.tickets.models import Ticket, TicketMessage

    m = REPLY_TOKEN_RE.search(parsed["to_headers"])
    if m:
        ticket = Ticket.objects.filter(reply_token=m.group(1).lower()).first()
        if ticket:
            return ticket

    ids = MESSAGE_ID_RE.findall(f"{parsed['in_reply_to']} {parsed.get('references', '')}")
    if ids:
        sent = (
            TicketMessage.objects.filter(message_id__in=ids)
            .exclude(kind="incoming_email")
            .select_related("ticket")
            .order_by("-created_at")
            .first()
        )
        if sent:
            return sent.ticket

    m = PLUS_TOKEN_RE.search(parsed["to_headers"]) or SUBJECT_TOKEN_RE.search(parsed["subject"])
    if m:
        ticket = Ticket.objects.select_related("created_by").filter(pk=int(m.group(1))).first()
        if ticket and _is_participant(ticket, parsed["from_addr"]):
            return ticket
    return None


def get_or_create_requester(addr, display_name=""):
    from apps.accounts.models import User

    addr = (addr or "").lower()
    existing = User.objects.filter(email__iexact=addr).first()
    if existing:
        return existing
    base = re.sub(r"[^a-z0-9._-]", "", addr.split("@")[0]) or "user"
    username = base
    i = 1
    while User.objects.filter(username=username).exists():
        i += 1
        username = f"{base}{i}"
    first, _, last = display_name.partition(" ")
    user = User.objects.create_user(
        username=username,
        email=addr,
        role="customer",
        first_name=first[:150],
        last_name=last[:150],
    )
    user.set_unusable_password()
    user.save(update_fields=["password"])
    return user


def is_automatic_reply(parsed):
    """Whether the mail came from an autoresponder or a bulk sender.

    Answering these is how two help desks end up replying to each other
    forever, so they never open a ticket or a customer account.
    """
    auto = (parsed.get("auto_submitted") or "").strip().lower()
    # RFC 3834: any Auto-Submitted value except "no" marks automatic mail.
    if auto not in AUTO_SUBMITTED_NONE:
        return True
    if (parsed.get("x_autoreply") or "").strip():
        return True
    if (parsed.get("precedence") or "").strip().lower() in BULK_PRECEDENCE:
        return True
    if (parsed.get("return_path") or "").replace(" ", "") == "<>":
        return True
    return _daemon_sender(parsed["from_addr"])


def ingest_email(raw_bytes, inbox=None):
    from apps.tickets.models import Attachment, Ticket, TicketMessage
    from apps.tickets.services import attachment_max_size

    parsed = parse_email(raw_bytes)
    mid = parsed["message_id"]
    if mid and TicketMessage.objects.filter(message_id=mid).exists():
        return {"status": "duplicate", "ticket": None, "message": None}

    ticket = find_ticket(parsed)
    automatic = is_automatic_reply(parsed)
    if ticket is None and automatic:
        # Automatic mail that isn't answering a ticket of ours is dropped: no
        # reply goes back, and no autoresponder opens tickets or accounts.
        # Automatic mail that threads onto a ticket is still recorded below.
        return {"status": "auto_reply", "ticket": None, "message": None}

    created_ticket = False
    # Ticket, message and attachments go in one transaction: the message row is
    # what the next poll dedupes on, so a partial write (attachment failure
    # after the ticket exists) would leave the mail UNSEEN and a later poll
    # would open a duplicate ticket.
    with transaction.atomic():
        requester = get_or_create_requester(parsed["from_addr"], parsed["from_name"])
        if ticket is None:
            subject = SUBJECT_TOKEN_RE.sub("", parsed["subject"]).strip() or "(no subject)"
            ticket = Ticket.objects.create(
                title=subject[:255],
                description=parsed["body"],
                created_by=requester,
                source="email",
                requester_email=parsed["from_addr"],
                status="open",
            )
            created_ticket = True

        message = TicketMessage.objects.create(
            ticket=ticket,
            author=requester if requester else None,
            kind="incoming_email",
            body=parsed["body"],
            is_public=True,
            from_email=parsed["from_addr"],
            message_id=mid,
            in_reply_to=parsed["in_reply_to"],
            created_at=timezone.now(),
        )
        max_size = attachment_max_size()
        skipped = []
        for att in parsed["attachments"]:
            # The same per-file cap web and API uploads get from add_attachments.
            if len(att["content"]) > max_size:
                skipped.append(att)
                continue
            cf = ContentFile(att["content"], name=att["filename"])
            Attachment.objects.create(
                ticket=ticket,
                message=message,
                file=cf,
                original_name=att["filename"][:255],
                content_type=att["content_type"][:120],
                size=len(att["content"]),
                uploaded_by=requester,
            )
        if skipped:
            # Leave agents a trace of what was dropped so they can ask for it.
            notes = "\n".join(
                f"[Attachment not imported: {a['filename']} ({len(a['content'])} bytes) "
                f"is over the {max_size}-byte limit]"
                for a in skipped
            )
            message.body = f"{message.body}\n\n{notes}" if message.body else notes
            message.save(update_fields=["body"])
        # Reopen a resolved/closed ticket when the customer replies. An
        # out-of-office answer to the resolving reply is not the customer coming
        # back, so automatic mail never reopens.
        if not created_ticket and not automatic and ticket.status in ("resolved", "closed"):
            ticket.status = "open"
            ticket.closed_at = None
            ticket.save(update_fields=["status", "closed_at"])
    return {
        "status": "created" if created_ticket else "appended",
        "ticket": ticket,
        "message": message,
    }
