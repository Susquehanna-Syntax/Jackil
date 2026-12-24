import hashlib
import re
from email import message_from_bytes
from email.policy import default as default_policy
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from apps.tenancy.access import STAFF_ROLES, in_organization
from apps.tenancy.models import Organization
from apps.tickets.recipients import (
    MAX_ADDRESSES,
    is_address,
    join_addresses,
    split_addresses,
)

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
# "[TKT-1042]" in the subject: the readable key Jackil puts on outbound mail.
# Sequential like the pk, so it gets the same participant-only trust.
KEY_TOKEN_RE = re.compile(r"\[([A-Z][A-Z0-9]{1,9})-(\d{1,18})\]")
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


# Tags whose contents a reader never sees.
_HIDDEN_TAGS = frozenset({"head", "style", "script", "title"})
# Tags that end a line, and the subset that also leaves a blank line.
_LINE_TAGS = frozenset({"div", "tr", "li", "dt", "dd", "hr"})
_PARAGRAPH_TAGS = frozenset(
    {"p", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "table", "ul", "ol"}
)


class _TextExtractor(HTMLParser):
    """The visible text of an HTML body, with block elements as line breaks.

    convert_charrefs decodes entities (&amp;, &nbsp;, &#8217;) as it goes."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._hidden = 0

    def _tail(self):
        return self.parts[-1] if self.parts else "\n\n"

    def _break(self, blank):
        # Consecutive block tags (Outlook wraps every line in a <div>) end
        # one line, not several.
        tail = self._tail()
        if blank and not tail.endswith("\n\n"):
            self.parts.append("\n" if tail.endswith("\n") else "\n\n")
        elif not blank and not tail.endswith("\n"):
            self.parts.append("\n")

    def handle_starttag(self, tag, attrs):
        if tag in _HIDDEN_TAGS:
            self._hidden += 1
        elif self._hidden:
            return
        elif tag == "br":
            self.parts.append("\n")  # always a line, even an empty one
        elif tag in _PARAGRAPH_TAGS:
            self._break(blank=True)
        elif tag in _LINE_TAGS:
            self._break(blank=False)
        elif tag in ("td", "th"):
            self.parts.append(" ")

    def handle_startendtag(self, tag, attrs):
        if not self._hidden and tag == "br":
            self.parts.append("\n")
        elif not self._hidden and (tag in _LINE_TAGS or tag in _PARAGRAPH_TAGS):
            self._break(blank=tag in _PARAGRAPH_TAGS)

    def handle_endtag(self, tag):
        if tag in _HIDDEN_TAGS:
            self._hidden = max(0, self._hidden - 1)
        elif not self._hidden and tag in _PARAGRAPH_TAGS:
            self._break(blank=True)
        elif not self._hidden and tag in ("div", "tr", "li"):
            self._break(blank=False)

    def handle_data(self, data):
        if not self._hidden:
            # Whitespace in HTML source is layout, not text: collapse it the
            # way a browser does. <br> and block tags supply the real breaks.
            text = re.sub(r"\s+", " ", data)
            if text == " " and self._tail().endswith("\n"):
                return  # indentation between block tags
            self.parts.append(text)


def html_to_text(raw_html):
    """Turn an HTML-only body into the text its reader saw."""
    parser = _TextExtractor()
    try:
        parser.feed(raw_html or "")
        parser.close()
    except Exception:  # noqa: BLE001 - keep whatever was read before the error
        pass
    text = "".join(parser.parts).replace("\u00a0", " ")
    lines = [line.strip() for line in text.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# Where quoted history starts in a reply: Gmail/Apple "On <date>, <name>
# wrote:", Outlook's "-----Original Message-----" banner, and Outlook's header
# block ("From: …" followed by "Sent: …" or "Date: …").
_RULE_RE = re.compile(r"[ \t]*[_-]{5,}[ \t]*")
_ORIGINAL_MESSAGE_RE = re.compile(r"^\s*-{3,}\s*Original Message\s*-{3,}\s*$", re.IGNORECASE)
_HEADER_FROM_RE = re.compile(r"^\s*\*?From:\*?\s+\S", re.IGNORECASE)
_HEADER_NEXT_RE = re.compile(r"^\s*\*?(?:Sent|Date):\*?\s+\S", re.IGNORECASE)


def _is_quote_start(lines, index):
    """Whether the older mail begins at this line: "On … wrote:", "Original
    message", or a From line with a date under it."""
    line = lines[index]
    folded = line.strip().lower()
    attribution = folded.startswith("on ") and folded.endswith(" wrote:")
    if attribution or _ORIGINAL_MESSAGE_RE.match(line):
        return True
    if not _HEADER_FROM_RE.match(line):
        return False
    following = [nxt for nxt in lines[index + 1 : index + 3] if nxt.strip()]
    return bool(following) and bool(_HEADER_NEXT_RE.match(following[0]))


def _reply_above_quote(lines, index, body):
    above = lines[:index]
    while above and not above[-1].strip():
        above.pop()
    # Outlook draws a rule above its header block.
    if above and _RULE_RE.fullmatch(above[-1]):
        above.pop()
    kept = "\n".join(above).rstrip()
    return kept if kept.strip() else (body or "").strip()


def strip_quoted_reply(body):
    """Cut the quoted history off a reply.

    Only for mail threaded onto an existing ticket: the earlier messages are
    already on it. A new ticket keeps everything, since a forwarded message
    is often the whole point of it. If nothing would be left above the
    marker, the body is returned untouched."""
    lines = (body or "").split("\n")
    for i in range(len(lines)):
        if _is_quote_start(lines, i):
            return _reply_above_quote(lines, i, body)
    return (body or "").strip()


def _email_body(msg):
    # Prefer the plain-text body; otherwise convert the HTML to text.
    body = ""
    try:
        part = msg.get_body(preferencelist=("plain",))
        if part is not None:
            body = part.get_content()
        else:
            html_part = msg.get_body(preferencelist=("html",))
            if html_part is not None:
                body = html_to_text(html_part.get_content())
    except Exception:
        body = ""
    return body


def _email_attachments(msg):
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
    return attachments


def _stripped_header(msg, name):
    return (msg.get(name, "") or "").strip()


def parse_email(raw_bytes):
    msg = message_from_bytes(raw_bytes, policy=default_policy)
    from_name, from_addr = parseaddr(msg.get("From", ""))
    to_headers = " ".join(
        filter(None, [msg.get("To", ""), msg.get("Cc", ""), msg.get("Delivered-To", "")])
    )
    body = _email_body(msg)
    attachments = _email_attachments(msg)
    return {
        "from_name": from_name,
        "from_addr": from_addr.lower(),
        "to_headers": to_headers,
        "cc": [address.lower() for _name, address in getaddresses(msg.get_all("Cc", []))],
        "subject": msg.get("Subject", "") or "",
        # Mail without an ID is told apart by its content.
        "message_id": _stripped_header(msg, "Message-ID")
        or HASH_PREFIX + hashlib.sha256(raw_bytes).hexdigest(),
        "in_reply_to": _stripped_header(msg, "In-Reply-To"),
        "references": _stripped_header(msg, "References"),
        "body": (body or "").strip(),
        "attachments": attachments,
        "auto_submitted": _stripped_header(msg, "Auto-Submitted"),
        "precedence": _stripped_header(msg, "Precedence"),
        "x_autoreply": _stripped_header(msg, "X-Autoreply"),
        # "<>" is the null sender every bounce carries (RFC 5321 §4.5.5).
        "return_path": _stripped_header(msg, "Return-Path"),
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


def _tickets(inbox):
    """The tickets that mail to *inbox* may name by number: its organization's."""
    from apps.tickets.models import Ticket

    tickets = Ticket.objects.select_related("created_by")
    return tickets.for_org(inbox.organization) if inbox is not None else tickets


def _by_legacy_pk(digits, inbox):
    """The ticket whose pk is *digits*, or None when the number is too big to
    be one (some backends reject an out-of-range pk instead of finding nothing).
    """
    if len(digits.lstrip("0")) > 18:
        return None
    return _tickets(inbox).filter(pk=int(digits)).first()


def _subject_keys(subject, inbox):
    """The ticket keys in *subject*, as (text, key). Only prefixes the inbox's
    organization has used count: "[JIRA-12]" is someone else's number, and part
    of the title."""
    from apps.tickets.models import TicketKeyCounter

    found = [(m.group(0), m.group(1), m.group(2)) for m in KEY_TOKEN_RE.finditer(subject)]
    if not found:
        return []
    counters = TicketKeyCounter.objects.all()
    if inbox is not None:
        counters = counters.filter(organization=inbox.organization_id)
    ours = set(counters.values_list("prefix", flat=True))
    return [(text, f"{prefix}-{number}") for text, prefix, number in found if prefix in ours]


def _strip_subject_tokens(subject, inbox):
    """Drop the "[TKT-1042]" / "[#1042]" markers Jackil puts on outbound
    subjects, so a message that opens a new ticket is not titled with another
    ticket's number."""
    for text, _key in _subject_keys(subject, inbox):
        subject = subject.replace(text, "")
    return SUBJECT_TOKEN_RE.sub("", subject).strip()


def find_ticket(parsed, inbox=None):
    """The ticket this email replies to, or None to open a new one: by what only
    people who were sent the thread know, else by its number."""
    return _going_on_in(_by_secret(parsed) or _by_number(parsed, inbox))


def _going_on_in(ticket):
    """Mail to a merged ticket belongs on the one it was merged into."""
    return ticket.merged_into or ticket if ticket else None


def _by_secret(parsed):
    """The ticket whose thread the sender was sent.

    1. The reply token in the address (support+t-<token>@). Unguessable, so
       whoever holds it was sent the thread: anyone on CC can reply.
    2. In-Reply-To / References naming a message Jackil sent. Message-IDs are
       random and only reach people who got the email.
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
            .filter(kind__in=("reply", "outgoing_email"))
            .select_related("ticket")
            .order_by("-created_at")
            .first()
        )
        if sent:
            return sent.ticket
    return None


def _by_number(parsed, inbox):
    """The ticket the email names: by the subject key ("[TKT-1042]") or the old
    pk formats (support+<id>@, "[#<id>]" in the subject).

    Honoured only when the sender is already on that ticket. Keys and pks are
    sequential, so they get no more trust than either alone: anyone else's mail
    opens a new ticket instead of posting a public reply on someone else's.
    They only name tickets of the organization whose *inbox* the mail came to.
    """
    for _text, key in _subject_keys(parsed["subject"], inbox):
        ticket = _tickets(inbox).filter(key=key).first()
        if ticket and _is_participant(ticket, parsed["from_addr"]):
            return ticket

    m = PLUS_TOKEN_RE.search(parsed["to_headers"]) or SUBJECT_TOKEN_RE.search(parsed["subject"])
    if m:
        ticket = _by_legacy_pk(m.group(1), inbox)
        if ticket and _is_participant(ticket, parsed["from_addr"]):
            return ticket
    return None


def get_or_create_requester(addr, display_name="", organization=None):
    """The account of whoever wrote. A new one is a customer of *organization*,
    or they could not see their own ticket."""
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
        organization=organization,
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


def _routing(inbox):
    """Department, priority and assignee for a ticket opened on this inbox."""
    if inbox is None:
        return {}
    assignee = inbox.default_assignee
    # Checked now, not when the inbox was saved: someone since demoted or
    # deactivated, or gone from the organization, must not keep receiving its tickets.
    if assignee and not (
        assignee.is_active
        and assignee.role in STAFF_ROLES
        and in_organization(assignee, inbox.organization_id)
    ):
        assignee = None
    return {
        "department": inbox.default_department,
        "priority": inbox.default_priority,
        "assigned_to": assignee,
    }


def _others(parsed, ticket):
    """Whom else the email was copied to: real addresses, not ours or the
    requester's."""
    from .email_service import is_own_inbox, recipient_for

    known = {parsed["from_addr"], recipient_for(ticket).lower()}
    found = [a for a in dict.fromkeys(parsed["cc"]) if is_address(a) and a not in known]
    return [a for a in found[:MAX_ADDRESSES] if not is_own_inbox(a)]


def _add_cc(ticket, addresses):
    merged = list(dict.fromkeys([*split_addresses(ticket.cc), *addresses]))[:MAX_ADDRESSES]
    if join_addresses(merged) != ticket.cc:
        ticket.cc = join_addresses(merged)
        ticket.save(update_fields=["cc"])


def _find_ingest_ticket(parsed, inbox):
    """The ticket this mail answers, and whether its sender was sent the thread:
    they hold its secret address, where a number in a subject can be guessed."""
    ticket = _by_secret(parsed)
    was_sent_the_thread = ticket is not None
    ticket = _going_on_in(ticket or _by_number(parsed, inbox))
    return ticket, was_sent_the_thread


def _skip_status(parsed, inbox):
    """Why this mail is not taken in (or None), and what was learned while checking:
    the ticket it answers, whether its sender was sent the thread, and whether a
    machine wrote it."""
    from apps.tickets.models import TicketMessage

    mid = parsed["message_id"]
    if mid and TicketMessage.objects.filter(message_id=mid).exists():
        return "duplicate", None, False, False
    if "@" not in parsed["from_addr"]:
        # Nobody to answer, and a blank address would match any account that
        # has none.
        return "no_sender", None, False, False

    ticket, was_sent_the_thread = _find_ingest_ticket(parsed, inbox)
    automatic = is_automatic_reply(parsed)
    if ticket is None and automatic:
        # Automatic mail that isn't answering a ticket of ours is dropped: no
        # reply goes back, and no autoresponder opens tickets or accounts.
        # Automatic mail that threads onto a ticket is still recorded below.
        return "auto_reply", None, False, automatic
    return None, ticket, was_sent_the_thread, automatic


def _notify_new_assignee(ticket, assignee):
    from apps.notifications.email import email_assigned
    from apps.notifications.service import notify

    # assigned_users is what the header and the ticket lists show.
    ticket.assigned_users.add(assignee)
    notify(assignee, f"You were assigned to “{ticket.title}”", actor=None, ticket=ticket)
    email_assigned(ticket, [assignee])


def _make_ticket(parsed, inbox, requester, organization):
    from apps.tickets.models import Ticket

    subject = _strip_subject_tokens(parsed["subject"], inbox) or "(no subject)"
    ticket = Ticket.objects.create(
        title=subject[:255],
        description=parsed["body"],
        created_by=requester,
        source="email",
        requester_email=parsed["from_addr"],
        status="open",
        inbox=inbox,
        organization=organization,
        **_routing(inbox),
    )
    assignee = ticket.assigned_to if inbox else None
    if assignee is not None and assignee == inbox.default_assignee:
        _notify_new_assignee(ticket, assignee)
    return ticket


def _adopt_inbox(ticket, inbox):
    if (
        inbox is not None
        and ticket.inbox_id is None
        and ticket.organization_id == inbox.organization_id
    ):
        # Threaded onto a ticket that never recorded an inbox: adopt this one
        # so replies leave from where the customer actually reached us.
        ticket.inbox = inbox
        ticket.save(update_fields=["inbox"])


def _is_staff_note(parsed, ticket, requester, created_ticket):
    from .email_service import recipient_for

    # Staff get notices they may answer from their mailbox. Unless the ticket
    # is their own, that answer is for colleagues: the customer never sees it.
    # From is easily forged, so the note names no author; the page shows the
    # address and that nobody checked it.
    return (
        not created_ticket
        and requester is not None
        and requester.role in STAFF_ROLES
        and in_organization(requester, ticket.organization_id)
        and parsed["from_addr"].strip().casefold() != recipient_for(ticket).strip().casefold()
    )


def _make_message(parsed, ticket, requester, created_ticket, staff_note, cc, mid):
    from apps.tickets.models import TicketMessage

    return TicketMessage.objects.create(
        ticket=ticket,
        author=None if staff_note else requester,
        kind="note" if staff_note else "incoming_email",
        # A reply quotes what is already on the ticket; a new ticket keeps it all.
        body=parsed["body"] if created_ticket else strip_quoted_reply(parsed["body"]),
        is_public=not staff_note,
        from_email=parsed["from_addr"],
        cc=join_addresses(cc),
        message_id=mid,
        in_reply_to=parsed["in_reply_to"],
        created_at=timezone.now(),
    )


def _note_skipped_attachments(message, skipped, max_size):
    # Leave agents a trace of what was dropped so they can ask for it.
    notes = "\n".join(
        f"[Attachment not imported: {a['filename']} ({len(a['content'])} bytes) "
        f"is over the {max_size}-byte limit]"
        for a in skipped
    )
    message.body = f"{message.body}\n\n{notes}" if message.body else notes
    message.save(update_fields=["body"])


def _store_files(parsed, ticket, message, requester, staff_note):
    from apps.tickets.models import Attachment
    from apps.tickets.services import attachment_max_size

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
            uploaded_by=None if staff_note else requester,
        )
    if skipped:
        _note_skipped_attachments(message, skipped, max_size)


def _after_message(ticket, requester, message, created_ticket, automatic, staff_note):
    """A customer's answer reopens the ticket and tells whoever has it."""
    from apps.tickets.events import ticket_replied
    from apps.tickets.models import Ticket
    from apps.tickets.services import change_status_and_priority

    # Reopen a resolved/closed ticket when the customer replies. An
    # out-of-office answer to the resolving reply is not the customer coming
    # back, so automatic mail never reopens.
    from_customer = not created_ticket and not automatic and not staff_note
    if from_customer and ticket.status in ("resolved", "closed"):
        change_status_and_priority(ticket, requester, status="open")
    if from_customer:
        ticket_replied.send(
            sender=Ticket, ticket=ticket, author=requester, message=message, kind=message.kind
        )
        from apps.notifications.email import email_assignees

        email_assignees(ticket, requester)


def ingest_email(raw_bytes, inbox=None):
    """Put one mail on a ticket: the one it answers, or a new one.

    Returns ``status`` ("created", "appended", or why it was left alone), and the
    ticket and message."""
    parsed = parse_email(raw_bytes)
    skip, ticket, was_sent_the_thread, automatic = _skip_status(parsed, inbox)
    if skip is not None:
        return {"status": skip, "ticket": None, "message": None}

    # Ticket, message and attachments go in one transaction: the message row is
    # what the next poll dedupes on, so a partial write (attachment failure
    # after the ticket exists) would leave the mail UNSEEN and a later poll
    # would open a duplicate ticket.
    with transaction.atomic():
        # The inbox decides whose ticket and customer this is, never the sender.
        source = ticket or inbox
        organization = source.organization if source else Organization.default()
        requester = get_or_create_requester(parsed["from_addr"], parsed["from_name"], organization)
        created_ticket = ticket is None
        if created_ticket:
            ticket = _make_ticket(parsed, inbox, requester, organization)
        else:
            _adopt_inbox(ticket, inbox)

        staff_note = _is_staff_note(parsed, ticket, requester, created_ticket)
        cc = _others(parsed, ticket)
        # Whoever is on CC gets every reply from now on, and anyone can forge a
        # From. So only someone who was sent the thread adds people themselves;
        # the ticket page offers the others to staff (recipients.py, copied_only).
        if was_sent_the_thread and not staff_note and not automatic:
            _add_cc(ticket, cc)
        message = _make_message(
            parsed, ticket, requester, created_ticket, staff_note, cc, parsed["message_id"]
        )
        _store_files(parsed, ticket, message, requester, staff_note)
        _after_message(ticket, requester, message, created_ticket, automatic, staff_note)
    return {
        "status": "created" if created_ticket else "appended",
        "ticket": ticket,
        "message": message,
    }
