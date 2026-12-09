import re
from email import message_from_bytes
from email.policy import default as default_policy
from email.utils import parseaddr
from html.parser import HTMLParser

from django.core.files.base import ContentFile
from django.utils import timezone

# support+t-<reply_token>@domain: the address replies are sent to.
REPLY_TOKEN_RE = re.compile(r"\+t-([0-9a-f]{16})@", re.IGNORECASE)
# Older formats that name the ticket by its pk. Guessable, so mail using them
# is only threaded when it comes from someone already on the ticket.
PLUS_TOKEN_RE = re.compile(r"\+(\d+)@")
SUBJECT_TOKEN_RE = re.compile(r"\[#(\d+)\]")
MESSAGE_ID_RE = re.compile(r"<[^<>\s]+>")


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


def strip_quoted_reply(body):
    """Cut the quoted history off a reply.

    Only for mail threaded onto an existing ticket: the earlier messages are
    already on it. A new ticket keeps everything, since a forwarded message
    is often the whole point of it. If nothing would be left above the
    marker, the body is returned untouched."""
    lines = (body or "").split("\n")
    for i, line in enumerate(lines):
        folded = line.strip().lower()
        attribution = folded.startswith("on ") and folded.endswith(" wrote:")
        quote_start = attribution or bool(_ORIGINAL_MESSAGE_RE.match(line))
        if not quote_start and _HEADER_FROM_RE.match(line):
            following = [nxt for nxt in lines[i + 1 : i + 3] if nxt.strip()]
            quote_start = bool(following) and bool(_HEADER_NEXT_RE.match(following[0]))
        if quote_start:
            above = lines[:i]
            while above and not above[-1].strip():
                above.pop()
            # Outlook draws a rule above its header block.
            if above and _RULE_RE.fullmatch(above[-1]):
                above.pop()
            kept = "\n".join(above).rstrip()
            return kept if kept.strip() else (body or "").strip()
    return (body or "").strip()


def parse_email(raw_bytes):
    msg = message_from_bytes(raw_bytes, policy=default_policy)
    from_name, from_addr = parseaddr(msg.get("From", ""))
    to_headers = " ".join(
        filter(None, [msg.get("To", ""), msg.get("Cc", ""), msg.get("Delivered-To", "")])
    )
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
    return {
        "from_name": from_name,
        "from_addr": from_addr.lower(),
        "to_headers": to_headers,
        "subject": msg.get("Subject", "") or "",
        "message_id": (msg.get("Message-ID", "") or "").strip(),
        "in_reply_to": (msg.get("In-Reply-To", "") or "").strip(),
        "references": (msg.get("References", "") or "").strip(),
        "body": (body or "").strip(),
        "attachments": attachments,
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


def ingest_email(raw_bytes, inbox=None):
    from apps.tickets.models import Attachment, Ticket, TicketMessage

    parsed = parse_email(raw_bytes)
    mid = parsed["message_id"]
    if mid and TicketMessage.objects.filter(message_id=mid).exists():
        return {"status": "duplicate", "ticket": None, "message": None}

    ticket = find_ticket(parsed)
    created_ticket = False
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
        # A reply quotes what is already on the ticket; a new ticket keeps it all.
        body=parsed["body"] if created_ticket else strip_quoted_reply(parsed["body"]),
        is_public=True,
        from_email=parsed["from_addr"],
        message_id=mid,
        in_reply_to=parsed["in_reply_to"],
        created_at=timezone.now(),
    )
    for att in parsed["attachments"]:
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
    # Reopen a resolved/closed ticket when the customer replies.
    if not created_ticket and ticket.status in ("resolved", "closed"):
        ticket.status = "open"
        ticket.closed_at = None
        ticket.save(update_fields=["status", "closed_at"])
    return {
        "status": "created" if created_ticket else "appended",
        "ticket": ticket,
        "message": message,
    }
