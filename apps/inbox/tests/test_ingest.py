from email.message import EmailMessage
from email.mime.base import MIMEBase
from unittest.mock import patch

from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings

from apps.accounts.models import Department, User
from apps.api.models import Webhook, WebhookDelivery
from apps.automation.models import AutomationRule
from apps.inbox.email_service import process_due, send_ticket_reply
from apps.inbox.ingest import (
    find_ticket,
    get_or_create_requester,
    html_to_text,
    ingest_email,
    is_automatic_reply,
    parse_email,
    strip_quoted_reply,
)
from apps.inbox.models import Inbox, OutboundEmail
from apps.tickets.models import Attachment, Ticket, TicketMessage


def _raw(
    sender="a@ex.com",
    to="support@jackil.local",
    subject="Help",
    body="hi",
    mid="<m1@ex>",
    in_reply_to="",
    cc="",
    headers=(),
):
    m = EmailMessage()
    m["From"] = sender
    m["To"] = to
    m["Subject"] = subject
    m["Message-ID"] = mid
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
    if cc:
        m["Cc"] = cc
    for name, value in headers:
        m[name] = value
    m.set_content(body)
    return m.as_bytes()


def _raw_with_attachment(
    sender="a@ex.com",
    to="support@jackil.local",
    filename="file.txt",
    content=b"hello",
):
    from email.mime.multipart import MIMEMultipart
    from email.mime.text import MIMEText

    m = MIMEMultipart()
    m["From"] = sender
    m["To"] = to
    m["Subject"] = "With attachment"
    m["Message-ID"] = "<m-att@ex>"
    body = MIMEText("body text")
    m.attach(body)
    att = MIMEBase("text", "plain")
    att.set_payload(content)
    att.add_header("Content-Disposition", "attachment", filename=filename)
    m.attach(att)
    return m.as_bytes()


class TestParseEmail(TestCase):
    def test_parses_basic_fields(self):
        data = parse_email(_raw(sender="Sender <from@example.com>", to="to@example.com"))
        self.assertEqual(data["from_name"], "Sender")
        self.assertEqual(data["from_addr"], "from@example.com")
        self.assertIn("to@example.com", data["to_headers"])
        self.assertEqual(data["subject"], "Help")
        self.assertEqual(data["message_id"], "<m1@ex>")
        self.assertEqual(data["body"], "hi")

    def test_cc_included_in_to_headers(self):
        data = parse_email(_raw(cc="cc@example.com"))
        self.assertIn("cc@example.com", data["to_headers"])

    def test_strips_html_when_no_plain_part(self):
        from email.mime.text import MIMEText

        m = MIMEText("<p>Hello <b>world</b></p>", _subtype="html")
        m["From"] = "a@ex.com"
        m["To"] = "b@ex.com"
        m["Message-ID"] = "<html-1@ex>"
        data = parse_email(m.as_bytes())
        self.assertEqual(data["body"], "Hello world")

    def test_attachments_parsed(self):
        raw = _raw_with_attachment()
        data = parse_email(raw)
        self.assertEqual(len(data["attachments"]), 1)
        self.assertEqual(data["attachments"][0]["filename"], "file.txt")
        self.assertEqual(data["attachments"][0]["content"], b"hello")

    def test_no_attachments_for_empty(self):
        data = parse_email(_raw())
        self.assertEqual(data["attachments"], [])

    def test_in_reply_to_field(self):
        data = parse_email(_raw(in_reply_to="<prev@ex.com>"))
        self.assertEqual(data["in_reply_to"], "<prev@ex.com>")

    def test_empty_subject_falls_back_to_empty_string(self):
        m = EmailMessage()
        m["From"] = "a@ex.com"
        m["To"] = "b@ex.com"
        m["Message-ID"] = "<no-subj@ex>"
        m.set_content("body")
        data = parse_email(m.as_bytes())
        self.assertEqual(data["subject"], "")


class TestFindTicket(TestCase):
    def test_plus_token_matches(self):
        ticket = Ticket.objects.create(
            title="Ticket one",
            description="desc",
            created_by=User.objects.create_user("u", "u@ex.com", "x"),
        )
        parsed = parse_email(_raw(sender="u@ex.com", to=f"support+{ticket.pk}@jackil.local"))
        self.assertEqual(find_ticket(parsed), ticket)

    def test_subject_token_matches(self):
        ticket = Ticket.objects.create(
            title="Ticket two",
            description="desc",
            created_by=User.objects.create_user("u", "u@ex.com", "x"),
        )
        parsed = parse_email(_raw(sender="u@ex.com", subject=f"[#{ticket.pk}] Re: hello"))
        self.assertEqual(find_ticket(parsed), ticket)

    def test_no_token_returns_none(self):
        parsed = parse_email(_raw(subject="Just a question"))
        self.assertIsNone(find_ticket(parsed))

    def test_plus_token_not_found_returns_none(self):
        parsed = parse_email(_raw(to="support+9999@jackil.local"))
        self.assertIsNone(find_ticket(parsed))


class TestReplyThreadingTrust(TestCase):
    """Mail is threaded onto an existing ticket only with proof it belongs."""

    def setUp(self):
        self.owner = User.objects.create_user("owner", "owner@ex.com", "x")
        self.ticket = Ticket.objects.create(
            title="Private",
            description="desc",
            created_by=self.owner,
            requester_email="owner@ex.com",
        )

    def test_reply_token_threads_from_any_sender(self):
        to = f"support+t-{self.ticket.reply_token}@jackil.local"
        parsed = parse_email(_raw(sender="cc-colleague@ex.com", to=to))
        self.assertEqual(find_ticket(parsed), self.ticket)

    def test_reply_token_is_case_insensitive(self):
        to = f"Support+T-{self.ticket.reply_token.upper()}@jackil.local"
        self.assertEqual(find_ticket(parse_email(_raw(to=to))), self.ticket)

    def test_unknown_reply_token_matches_nothing(self):
        parsed = parse_email(_raw(to="support+t-0123456789abcdef@jackil.local"))
        self.assertIsNone(find_ticket(parsed))

    def test_in_reply_to_a_message_jackil_sent(self):
        TicketMessage.objects.create(
            ticket=self.ticket,
            kind="reply",
            body="answer",
            message_id="<sent-123@jackil.local>",
        )
        parsed = parse_email(_raw(sender="other@ex.com", in_reply_to="<sent-123@jackil.local>"))
        self.assertEqual(find_ticket(parsed), self.ticket)

    def test_references_header_also_counts(self):
        TicketMessage.objects.create(
            ticket=self.ticket,
            kind="reply",
            body="answer",
            message_id="<sent-456@jackil.local>",
        )
        raw = _raw(sender="other@ex.com").replace(
            b"Message-ID:", b"References: <x@y> <sent-456@jackil.local>\nMessage-ID:"
        )
        self.assertEqual(find_ticket(parse_email(raw)), self.ticket)

    def test_in_reply_to_an_inbound_message_is_not_trusted(self):
        TicketMessage.objects.create(
            ticket=self.ticket,
            kind="incoming_email",
            body="hi",
            message_id="<customer-chose-this@ex.com>",
            from_email="owner@ex.com",
        )
        parsed = parse_email(
            _raw(sender="stranger@evil.test", in_reply_to="<customer-chose-this@ex.com>")
        )
        self.assertIsNone(find_ticket(parsed))

    def test_stranger_using_pk_in_subject_opens_new_ticket(self):
        result = ingest_email(
            _raw(sender="stranger@evil.test", subject=f"[#{self.ticket.pk}] gotcha", mid="<s1@x>")
        )
        self.assertEqual(result["status"], "created")
        self.assertNotEqual(result["ticket"].pk, self.ticket.pk)
        self.assertFalse(self.ticket.messages.exists())

    def test_stranger_using_pk_plus_address_opens_new_ticket(self):
        result = ingest_email(
            _raw(
                sender="stranger@evil.test",
                to=f"support+{self.ticket.pk}@jackil.local",
                mid="<s2@x>",
            )
        )
        self.assertEqual(result["status"], "created")
        self.assertFalse(self.ticket.messages.exists())

    def test_previous_email_sender_may_use_legacy_subject(self):
        TicketMessage.objects.create(
            ticket=self.ticket,
            kind="incoming_email",
            body="hi",
            from_email="Helper@ex.com",
        )
        parsed = parse_email(_raw(sender="helper@ex.com", subject=f"[#{self.ticket.pk}] Re: x"))
        self.assertEqual(find_ticket(parsed), self.ticket)

    def test_reply_with_key_subject_threads_to_ticket(self):
        parsed = parse_email(_raw(sender="owner@ex.com", subject=f"[{self.ticket.key}] Re: hi"))
        self.assertEqual(find_ticket(parsed), self.ticket)

    def test_stranger_using_key_in_subject_opens_new_ticket(self):
        result = ingest_email(
            _raw(
                sender="stranger@evil.test",
                subject=f"[{self.ticket.key}] gotcha",
                mid="<s3@x>",
            )
        )
        self.assertEqual(result["status"], "created")
        self.assertNotEqual(result["ticket"].pk, self.ticket.pk)
        self.assertFalse(self.ticket.messages.exists())

    def test_previous_email_sender_may_use_key_subject(self):
        TicketMessage.objects.create(
            ticket=self.ticket,
            kind="incoming_email",
            body="hi",
            from_email="Helper@ex.com",
        )
        parsed = parse_email(_raw(sender="helper@ex.com", subject=f"[{self.ticket.key}] Re: x"))
        self.assertEqual(find_ticket(parsed), self.ticket)

    def test_unknown_key_in_subject_matches_nothing(self):
        parsed = parse_email(_raw(sender="owner@ex.com", subject="[TKT-987654] Re: hi"))
        self.assertIsNone(find_ticket(parsed))

    def test_reply_with_legacy_pk_subject_still_threads(self):
        parsed = parse_email(_raw(sender="owner@ex.com", subject=f"[#{self.ticket.pk}] Re: hi"))
        self.assertEqual(find_ticket(parsed), self.ticket)

    def test_tickets_get_distinct_tokens(self):
        other = Ticket.objects.create(title="b", description="d", created_by=self.owner)
        self.assertNotEqual(other.reply_token, self.ticket.reply_token)
        self.assertRegex(self.ticket.reply_token, r"^[0-9a-f]{16}$")


class TestGetOrCreateRequester(TestCase):
    def test_creates_customer_user(self):
        user = get_or_create_requester("new@example.com", "New User")
        self.assertEqual(user.email, "new@example.com")
        self.assertEqual(user.role, "customer")
        self.assertTrue(user.has_usable_password() is False)
        self.assertEqual(user.first_name, "New")
        self.assertEqual(user.last_name, "User")

    def test_reuses_existing_user(self):
        addr = "same@example.com"
        user1 = get_or_create_requester(addr, "First Name")
        user2 = get_or_create_requester(addr, "Other Name")
        self.assertEqual(user1.pk, user2.pk)

    def test_generates_unique_username(self):
        User.objects.create_user("user", "other@example.com", "x")
        user = get_or_create_requester("user@example.com", "User Name")
        self.assertTrue(user.username.startswith("user"))
        self.assertNotEqual(user.username, "user")

    def test_special_chars_in_email_local_part(self):
        user = get_or_create_requester("john.doe+tag@example.com", "")
        self.assertEqual(user.email, "john.doe+tag@example.com")
        self.assertIn("john.doe", user.username)


class TestIngestEmail(TestCase):
    def test_new_email_opens_ticket(self):
        result = ingest_email(
            _raw(
                sender="newperson@example.com",
                to="support@jackil.local",
                subject="Printer is broken",
                body="It jams every time.",
            )
        )
        self.assertEqual(result["status"], "created")
        self.assertEqual(result["ticket"].source, "email")
        self.assertEqual(result["ticket"].requester_email, "newperson@example.com")
        self.assertEqual(result["ticket"].status, "open")
        msg = result["message"]
        self.assertEqual(msg.kind, "incoming_email")
        self.assertEqual(msg.is_public, True)
        self.assertEqual(msg.from_email, "newperson@example.com")

    def test_plus_token_threads_onto_ticket(self):
        ticket = Ticket.objects.create(
            title="Existing",
            description="desc",
            created_by=User.objects.create_user("u", "u@ex.com", "x"),
        )
        result = ingest_email(_raw(sender="u@ex.com", to=f"support+{ticket.pk}@jackil.local"))
        self.assertEqual(result["status"], "appended")
        self.assertEqual(result["ticket"].pk, ticket.pk)
        self.assertEqual(Ticket.objects.count(), 1)

    def test_subject_token_threads_onto_ticket(self):
        ticket = Ticket.objects.create(
            title="Existing",
            description="desc",
            created_by=User.objects.create_user("u", "u@ex.com", "x"),
        )
        result = ingest_email(_raw(sender="u@ex.com", subject=f"[#{ticket.pk}] Re: hello"))
        self.assertEqual(result["status"], "appended")
        self.assertEqual(result["ticket"].pk, ticket.pk)

    def test_duplicate_message_id_skipped(self):
        result1 = ingest_email(_raw(mid="<dup@ex>"))
        self.assertEqual(result1["status"], "created")
        result2 = ingest_email(_raw(mid="<dup@ex>"))
        self.assertEqual(result2["status"], "duplicate")
        self.assertIsNone(result2["message"])

    def test_attachment_is_stored(self):
        result = ingest_email(_raw_with_attachment())
        self.assertEqual(result["ticket"].attachments.count(), 1)
        att = result["ticket"].attachments.first()
        self.assertEqual(att.original_name, "file.txt")
        self.assertGreater(att.size, 0)

    def test_reply_reopens_closed_ticket(self):
        ticket = Ticket.objects.create(
            title="Closed ticket",
            description="desc",
            created_by=User.objects.create_user("u", "u@ex.com", "x"),
            status="closed",
        )
        result = ingest_email(_raw(sender="u@ex.com", to=f"support+{ticket.pk}@jackil.local"))
        self.assertEqual(result["status"], "appended")
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "open")
        self.assertIsNone(ticket.closed_at)

    def test_no_subject_creates_no_subject_title(self):
        result = ingest_email(_raw(subject="", body="some body"))
        self.assertEqual(result["ticket"].title, "(no subject)")

    def test_subject_token_stripped_from_title(self):
        result = ingest_email(_raw(sender="a@ex.com", subject="[#99] Re: Problem", body="desc"))
        self.assertEqual(result["ticket"].title, "Re: Problem")

    def test_key_token_stripped_from_title(self):
        result = ingest_email(_raw(sender="a@ex.com", subject="[TKT-99] Re: Problem", body="desc"))
        self.assertEqual(result["ticket"].title, "Re: Problem")

    def test_another_systems_key_stays_in_the_title(self):
        result = ingest_email(_raw(sender="a@ex.com", subject="[JIRA-12] Printer", body="desc"))
        self.assertEqual(result["ticket"].title, "[JIRA-12] Printer")

    def test_our_key_is_found_behind_another_systems_key(self):
        first = ingest_email(_raw(sender="a@ex.com", subject="Printer", body="x", mid="<k1@x>"))
        key = first["ticket"].key
        again = ingest_email(
            _raw(sender="a@ex.com", subject=f"[JIRA-12] Re: [{key}] Printer", mid="<k2@x>")
        )
        self.assertEqual(again["ticket"], first["ticket"])

    def test_subject_with_very_long_number_opens_new_ticket(self):
        subject = f"[#{'7' * 40}] Re: Problem"
        result = ingest_email(_raw(sender="a@ex.com", subject=subject, body="desc"))
        self.assertEqual(result["status"], "created")
        self.assertEqual(result["ticket"].title, "Re: Problem")


class AutomaticReplyTests(TestCase):
    """Autoresponders and bulk senders must not open tickets or accounts."""

    def setUp(self):
        self.agent = User.objects.create_user(username="agent", password="x", role="agent")

    def _ticket(self, requester_email="customer@example.com"):
        return Ticket.objects.create(
            title="Printer down",
            description="It is down",
            created_by=self.agent,
            requester_email=requester_email,
        )

    @override_settings(MAX_ATTACHMENT_SIZE=10)
    def test_attachment_over_cap_is_skipped(self):
        # Mail import used to store attachments without the size check that
        # ticket uploads get from tickets.services.
        result = ingest_email(_raw_with_attachment(content=b"x" * 11))
        self.assertEqual(result["status"], "created")
        self.assertEqual(Attachment.objects.count(), 0)

    @override_settings(MAX_ATTACHMENT_SIZE=10)
    def test_attachment_under_cap_is_stored(self):
        result = ingest_email(_raw_with_attachment(content=b"x" * 10))
        self.assertEqual(result["ticket"].attachments.count(), 1)

    def test_daemon_sender_headers_are_parsed(self):
        parsed = parse_email(
            _raw(headers=[("Auto-Submitted", "auto-replied"), ("Precedence", "list")])
        )
        self.assertEqual(parsed["auto_submitted"], "auto-replied")
        self.assertEqual(parsed["precedence"], "list")

    def test_plain_mail_is_not_an_automatic_reply(self):
        self.assertFalse(is_automatic_reply(parse_email(_raw())))
        self.assertFalse(is_automatic_reply(parse_email(_raw(headers=[("Auto-Submitted", "no")]))))

    def test_auto_submitted_value_marks_automatic_reply(self):
        for value in ("auto-replied", "auto-generated", "AUTO-REPLIED"):
            parsed = parse_email(_raw(headers=[("Auto-Submitted", value)]))
            self.assertTrue(is_automatic_reply(parsed), value)

    def test_autoreply_header_and_bulk_precedence_mark_automatic_reply(self):
        for headers in (
            [("X-Autoreply", "yes")],
            [("Precedence", "bulk")],
            [("Precedence", "junk")],
            [("Precedence", "list")],
        ):
            parsed = parse_email(_raw(headers=headers))
            self.assertTrue(is_automatic_reply(parsed), headers)

    def test_daemon_senders_mark_automatic_reply(self):
        senders = [
            "mailer-daemon@ex.com",
            "MAILER-DAEMON <mailer-daemon@ex.com>",
            "mailer.daemon@mail.example",
            "postmaster@other.example",
            "no-reply@service.example",
            "DoNotReply@service.example",
            "bounces+12345@mail.example",
            "owner-biglist@lists.example",
            "biglist-request@lists.example",
        ]
        for sender in senders:
            parsed = parse_email(_raw(sender=sender))
            self.assertTrue(is_automatic_reply(parsed), sender)

    def test_local_part_containing_a_daemon_name_is_not_automatic(self):
        # People whose local part merely contains one of the markers.
        for sender in (
            "postmaster-general@acme.com",
            "mailer-daemons-r-us@ex.com",
            "abuse@isp.example",
            "error-reports@acme.com",
            "bounce-rate@acme.com",
        ):
            parsed = parse_email(_raw(sender=sender))
            self.assertFalse(is_automatic_reply(parsed), sender)

    def test_automatic_reply_without_a_ticket_creates_no_ticket_or_user(self):
        before = User.objects.count()
        result = ingest_email(
            _raw(
                sender="mailer-daemon@remote.example",
                subject="Re: out of office",
                headers=[("Auto-Submitted", "auto-replied")],
            )
        )
        self.assertEqual(result["status"], "auto_reply")
        self.assertIsNone(result["ticket"])
        self.assertIsNone(result["message"])
        self.assertEqual(Ticket.objects.count(), 0)
        self.assertEqual(User.objects.count(), before)

    def test_automatic_reply_sends_nothing_and_repeats_do_not_accumulate(self):
        with self.settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"):
            raw = _raw(sender="autoreply@remote.example", headers=[("X-Autoreply", "yes")])
            first = ingest_email(raw)
            second = ingest_email(raw)
        self.assertEqual(first["status"], "auto_reply")
        self.assertEqual(second["status"], "auto_reply")
        self.assertEqual(TicketMessage.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    def test_mutual_auto_replies_do_not_accumulate_tickets(self):
        # The issue's repro: two help desks auto-replying to each other. Each
        # round of the loop opened a ticket and a customer account before.
        for i in range(5):
            result = ingest_email(
                _raw(
                    sender="auto-reply@other.example",
                    subject=f"[#1] Re: Out of Office {i}",
                    mid=f"<loop-{i}@other.example>",
                    headers=[("Auto-Submitted", "auto-replied")],
                )
            )
            self.assertEqual(result["status"], "auto_reply")
        self.assertEqual(Ticket.objects.count(), 0)
        self.assertEqual(User.objects.filter(role="customer").count(), 0)

    def test_automatic_reply_threaded_onto_a_ticket_is_still_recorded(self):
        ticket = self._ticket()
        inbox = Inbox.objects.create(
            name="Support", email_address="support@jackil.local", is_default=True, active=True
        )
        result = ingest_email(
            _raw(
                sender="noreply@remote.example",
                to=inbox.reply_to_address(ticket),
                subject=f"[#{ticket.pk}] Re: Printer down",
                headers=[("Auto-Submitted", "auto-replied")],
            )
        )
        self.assertEqual(result["status"], "appended")
        self.assertEqual(result["ticket"], ticket)
        self.assertEqual(result["message"].kind, "incoming_email")

    def test_automatic_reply_answering_our_sent_mail_is_recorded(self):
        # Vacation replies arrive answering the mail we sent, whose subject
        # carries no reply token; they thread in by Reply-To and stay on the
        # ticket instead of opening a new one.
        ticket = self._ticket()
        inbox = Inbox.objects.create(
            name="Support", email_address="support@jackil.local", is_default=True, active=True
        )
        TicketMessage.objects.create(
            ticket=ticket,
            author=self.agent,
            kind="outgoing_email",
            body="We are looking into this.",
            message_id="<outbound-1@jackil.local>",
            is_public=True,
        )
        result = ingest_email(
            _raw(
                sender="vacation@remote.example",
                to=inbox.reply_to_address(ticket),
                subject="Out of office",
                headers=[("Auto-Submitted", "auto-replied")],
            )
        )
        self.assertEqual(result["status"], "appended")
        self.assertEqual(result["ticket"], ticket)


class AutomaticReplyFollowupTests(TestCase):
    """Null senders, reopening, and the trace left for oversize attachments."""

    def setUp(self):
        self.agent = User.objects.create_user(username="agent", password="x", role="agent")

    def _ticket(self, requester_email="customer@example.com"):
        return Ticket.objects.create(
            title="Printer down",
            description="It is down",
            created_by=self.agent,
            requester_email=requester_email,
        )

    def test_null_return_path_marks_automatic_reply(self):
        parsed = parse_email(_raw(sender="alerts@ex.com", headers=[("Return-Path", "<>")]))
        self.assertTrue(is_automatic_reply(parsed))

    def test_automatic_reply_does_not_reopen_a_resolved_ticket(self):
        # An out-of-office answer to the resolving reply used to reopen it.
        ticket = self._ticket()
        ticket.status = "resolved"
        ticket.save(update_fields=["status"])
        inbox = Inbox.objects.create(
            name="Support", email_address="support@jackil.local", is_default=True, active=True
        )
        result = ingest_email(
            _raw(
                sender="customer@example.com",
                to=inbox.reply_to_address(ticket),
                subject="Out of office",
                headers=[("Auto-Submitted", "auto-replied")],
            )
        )
        self.assertEqual(result["status"], "appended")
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "resolved")

    def test_human_reply_still_reopens_a_resolved_ticket(self):
        ticket = self._ticket()
        ticket.status = "resolved"
        ticket.save(update_fields=["status"])
        inbox = Inbox.objects.create(
            name="Support", email_address="support@jackil.local", is_default=True, active=True
        )
        AutomationRule.objects.create(
            name="R", trigger="on_reply", actions=[{"type": "add_tag", "value": "answered"}]
        )
        Webhook.objects.create(name="H", url="https://x.example", events=["*"])
        with self.captureOnCommitCallbacks(execute=True):
            ingest_email(
                _raw(
                    sender="customer@example.com",
                    to=inbox.reply_to_address(ticket),
                    subject="Still broken",
                )
            )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "open")
        self.assertEqual(ticket.tag_list, ["answered"])
        sent = WebhookDelivery.objects.values_list("event", flat=True)
        self.assertEqual(set(sent), {"ticket.status_changed", "ticket.replied"})

    @override_settings(MAX_ATTACHMENT_SIZE=10)
    def test_skipped_attachment_is_noted_on_the_message(self):
        result = ingest_email(_raw_with_attachment(filename="big.bin", content=b"x" * 11))
        self.assertIn("Attachment not imported: big.bin (11 bytes)", result["message"].body)


class FakeIMAP:
    """An IMAP server holding messages by UID, enough for the poller."""

    def __init__(self, messages, capabilities=("IMAP4REV1",), delimiter="/"):
        self.messages = dict(messages)  # uid (int) -> raw bytes
        self.flags = {uid: set() for uid in self.messages}
        self.folders = {"INBOX": {}}
        self.capabilities = tuple(capabilities)
        self.delimiter = delimiter
        self.expunged = []
        self.logged_out = False

    def login(self, user, password):
        return "OK", [b"logged in"]

    def select(self, mailbox):
        return ("OK", [b"1"]) if mailbox == '"INBOX"' else ("NO", [b"no such folder"])

    def list(self, ref, pattern):
        return "OK", [f'(\\Noselect) "{self.delimiter}" ""'.encode()]

    def create(self, mailbox):
        name = mailbox.strip('"')
        if name in self.folders:
            return "NO", [b"exists"]
        self.folders[name] = {}
        return "OK", [b"created"]

    def uid(self, command, *args):
        command = command.upper()
        if command == "SEARCH":
            unseen = [
                str(u).encode() for u in sorted(self.messages) if "\\Seen" not in self.flags[u]
            ]
            return "OK", [b" ".join(unseen)]
        uid = int(args[0])
        if uid not in self.messages:
            return "NO", [b"no such message"]
        if command == "FETCH":
            assert args[1] == "(BODY.PEEK[])", args[1]
            return "OK", [(f"1 (UID {uid} BODY[] {{1}}".encode(), self.messages[uid]), b")"]
        if command == "STORE":
            for flag in args[2].strip("()").split():
                self.flags[uid].add(flag)
            return "OK", [b""]
        if command in ("COPY", "MOVE"):
            dest = args[1].strip('"')
            if dest not in self.folders:
                return "NO", [b"no such folder"]
            self.folders[dest][uid] = self.messages[uid]
            if command == "MOVE":
                del self.messages[uid]
            return "OK", [b""]
        if command == "EXPUNGE":
            if "\\Deleted" in self.flags[uid]:
                del self.messages[uid]
                self.expunged.append(uid)
            return "OK", [b""]
        raise AssertionError(f"unexpected UID {command}")

    def logout(self):
        self.logged_out = True
        return "BYE", [b""]


@override_settings(MAIL_FAILURE_LIMIT=3, MAIL_FAILED_FOLDER="Jackil/Failed")
class TestPoller(TestCase):
    def setUp(self):
        from apps.inbox.models import Inbox

        self.inbox = Inbox.objects.create(
            name="Support",
            email_address="support@jackil.local",
            active=True,
            imap_host="mail.example",
            imap_port=993,
            imap_password="x",
        )
        self.admin = User.objects.create_user("boss", "boss@ex.com", "x", role="admin")

    def _poll(self, server, **kw):
        from apps.inbox import poller

        with patch.object(poller, "connect", return_value=server):
            return poller.poll_one(self.inbox, **kw)

    def test_good_mail_is_imported_and_marked_seen(self):
        server = FakeIMAP({1: _raw(mid="<a@ex>"), 2: _raw(mid="<b@ex>")})
        self.assertEqual(self._poll(server), 2)
        self.assertEqual(Ticket.objects.count(), 2)
        self.assertEqual(server.flags[1], {"\\Seen"})
        self.inbox.refresh_from_db()
        self.assertEqual(self.inbox.last_poll_status, "ok: 2 message(s)")
        self.assertEqual(self.inbox.poll_lock, "")
        self.assertTrue(server.logged_out)

    def test_one_bad_message_does_not_block_the_rest(self):
        """The issue's repro: an error on one message aborted the whole inbox."""
        from apps.inbox import ingest

        real = ingest.ingest_email
        bad = _raw(mid="<bad@ex>", subject="poison")

        def flaky(raw, inbox=None):
            if raw == bad:
                raise RuntimeError("attachment storage failed")
            return real(raw, inbox=inbox)

        server = FakeIMAP({1: bad, 2: _raw(mid="<good@ex>")})
        with patch("apps.inbox.poller.ingest_email", side_effect=flaky):
            self.assertEqual(self._poll(server), 1)
        self.assertEqual(Ticket.objects.count(), 1)
        self.assertNotIn("\\Seen", server.flags[1])  # retried next poll
        self.assertIn("\\Seen", server.flags[2])
        self.inbox.refresh_from_db()
        self.assertIn("1 could not be imported", self.inbox.last_poll_status)

    def test_message_is_moved_aside_after_the_limit_and_admins_told(self):
        from apps.inbox.models import InboundFailure
        from apps.notifications.models import Notification

        server = FakeIMAP({7: _raw(mid="<bad@ex>")})
        with patch("apps.inbox.poller.ingest_email", side_effect=RuntimeError("boom")):
            for _ in range(2):
                self._poll(server)
            self.assertIn(7, server.messages)
            self.assertEqual(InboundFailure.objects.get().attempts, 2)
            self._poll(server)
        self.assertIn(7, server.folders["Jackil/Failed"])
        self.assertEqual(server.flags[7], {"\\Seen", "\\Deleted"})
        self.assertEqual(server.expunged, [])  # no UIDPLUS: never a bare EXPUNGE
        self.assertFalse(InboundFailure.objects.exists())
        self.assertEqual(Notification.objects.filter(recipient=self.admin).count(), 1)

    def test_attempts_are_counted_per_message(self):
        """A new bad message must not inherit an older one's failures."""
        from apps.inbox.models import InboundFailure

        old = _raw(mid="<old@ex>")
        server = FakeIMAP({1: old})
        with patch("apps.inbox.poller.ingest_email", side_effect=RuntimeError("boom")):
            self._poll(server)
            self._poll(server)
            server.messages[2] = _raw(mid="<new@ex>")
            server.flags[2] = set()
            self._poll(server)
        self.assertIn(1, server.folders["Jackil/Failed"])
        self.assertIn(2, server.messages)
        self.assertNotIn("\\Deleted", server.flags[2])
        self.assertEqual(InboundFailure.objects.get().attempts, 1)

    def test_move_and_uid_expunge_are_used_when_offered(self):
        server = FakeIMAP({4: _raw(mid="<bad@ex>")}, capabilities=("IMAP4REV1", "MOVE"))
        with patch("apps.inbox.poller.ingest_email", side_effect=RuntimeError("boom")):
            for _ in range(3):
                self._poll(server)
        self.assertNotIn(4, server.messages)
        self.assertIn(4, server.folders["Jackil/Failed"])

        server = FakeIMAP({5: _raw(mid="<bad2@ex>")}, capabilities=("IMAP4REV1", "UIDPLUS"))
        with patch("apps.inbox.poller.ingest_email", side_effect=RuntimeError("boom")):
            for _ in range(3):
                self._poll(server)
        self.assertEqual(server.expunged, [5])

    def test_failed_folder_uses_the_server_separator(self):
        server = FakeIMAP({4: _raw(mid="<bad@ex>")}, delimiter=".")
        with patch("apps.inbox.poller.ingest_email", side_effect=RuntimeError("boom")):
            for _ in range(3):
                self._poll(server)
        self.assertIn(4, server.folders["Jackil.Failed"])

    def test_success_after_a_failure_clears_the_record(self):
        from apps.inbox.models import InboundFailure

        server = FakeIMAP({1: _raw(mid="<x@ex>")})
        with patch("apps.inbox.poller.ingest_email", side_effect=RuntimeError("boom")):
            self._poll(server)
        self.assertTrue(InboundFailure.objects.exists())
        self._poll(server)
        self.assertFalse(InboundFailure.objects.exists())
        self.assertEqual(Ticket.objects.count(), 1)

    def test_a_held_lock_skips_the_poll(self):
        self.assertTrue(self.inbox.try_lock("other"))
        server = FakeIMAP({1: _raw(mid="<a@ex>")})
        self.assertEqual(self._poll(server), 0)
        self.assertEqual(Ticket.objects.count(), 0)
        self.inbox.refresh_from_db()
        self.assertEqual(self.inbox.poll_lock, "other")

    @override_settings(MAIL_POLL_LOCK_SECONDS=60)
    def test_an_expired_lock_is_taken_over(self):
        """A poller that died mid-run must not block the inbox forever."""
        from datetime import timedelta

        from django.utils import timezone

        from apps.inbox.models import Inbox

        Inbox.objects.filter(pk=self.inbox.pk).update(
            poll_lock="dead", poll_locked_at=timezone.now() - timedelta(minutes=5)
        )
        self.assertEqual(self._poll(FakeIMAP({1: _raw(mid="<a@ex>")})), 1)
        self.inbox.refresh_from_db()
        self.assertEqual(self.inbox.poll_lock, "")

    def test_bad_folder_is_reported_and_lock_released(self):
        self.inbox.imap_folder = "Missing"
        self.inbox.save()
        self._poll(FakeIMAP({}))
        self.inbox.refresh_from_db()
        self.assertTrue(self.inbox.last_poll_status.startswith("error: cannot open folder"))
        self.assertEqual(self.inbox.poll_lock, "")

    def test_command_polls_active_inboxes(self):
        from django.core.management import call_command

        with patch("apps.inbox.poller.connect", return_value=FakeIMAP({1: _raw(mid="<c@ex>")})):
            call_command("poll_inbox")
        self.assertEqual(Ticket.objects.count(), 1)


class TestIngestAtomicAndDedupe(TestCase):
    def test_attachment_failure_leaves_nothing_behind(self):
        """A failure after the ticket row existed left a ticket with no message,
        and the next poll opened a duplicate."""
        with patch(
            "apps.tickets.models.Attachment.objects.create", side_effect=OSError("disk full")
        ):
            with self.assertRaises(OSError):
                ingest_email(_raw_with_attachment())
        self.assertEqual(Ticket.objects.count(), 0)
        self.assertEqual(TicketMessage.objects.count(), 0)
        self.assertFalse(User.objects.filter(email="a@ex.com").exists())

    def test_mail_without_message_id_is_deduped_by_content(self):
        m = EmailMessage()
        m["From"] = "a@ex.com"
        m["To"] = "support@jackil.local"
        m["Subject"] = "no id"
        m.set_content("hello")
        raw = m.as_bytes()
        self.assertEqual(ingest_email(raw)["status"], "created")
        self.assertEqual(ingest_email(raw)["status"], "duplicate")
        self.assertTrue(TicketMessage.objects.get().message_id.startswith("sha256:"))


def _raw_html_only(
    html, sender="a@ex.com", subject="Help", mid="<h1@ex>", to="support@jackil.local"
):
    m = EmailMessage()
    m["From"] = sender
    m["To"] = to
    m["Subject"] = subject
    m["Message-ID"] = mid
    m.set_content(html, subtype="html")
    return m.as_bytes()


class TestHtmlToText(SimpleTestCase):
    def test_hidden_elements_are_dropped(self):
        text = html_to_text(
            "<html><head><title>T</title><style>p{color:red}</style></head>"
            "<body><p>Visible</p><script>alert(1)</script></body></html>"
        )
        self.assertEqual(text, "Visible")

    def test_entities_are_decoded(self):
        self.assertEqual(
            html_to_text("<p>A&nbsp;&amp;&nbsp;B &lt;ok&gt; &#8217;</p>"), "A & B <ok> \u2019"
        )

    def test_breaks_and_paragraphs_are_kept(self):
        text = html_to_text("<p>One<br>Two</p><p>Three</p>")
        self.assertEqual(text, "One\nTwo\n\nThree")

    def test_outlook_div_per_line_gives_one_break_each(self):
        html = "<div>Hello,</div>\n  <div>Line two</div>\n  <div><br></div>\n  <div>Thanks</div>"
        self.assertEqual(html_to_text(html), "Hello,\nLine two\n\nThanks")

    def test_source_whitespace_is_collapsed(self):
        self.assertEqual(
            html_to_text("<p>word\n   wrapped\tin source</p>"), "word wrapped in source"
        )

    def test_table_cells_and_rows(self):
        self.assertEqual(
            html_to_text("<table><tr><td>a</td><td>b</td></tr><tr><td>c</td></tr></table>"),
            "a b\nc",
        )

    def test_malformed_markup_keeps_the_text(self):
        self.assertIn("still here", html_to_text("<p>still here<div><b>unclosed"))


class TestStripQuotedReply(SimpleTestCase):
    def test_gmail_attribution_is_cut(self):
        body = "Thanks, that fixed it.\n\nOn Tue, Dec 8, 2026 at 9:00 AM Bob <b@ex.com> wrote:\n> earlier"
        self.assertEqual(strip_quoted_reply(body), "Thanks, that fixed it.")

    def test_outlook_banner_is_cut(self):
        body = "Done.\n\n-----Original Message-----\nFrom: Support\nSent: Monday\n\nold"
        self.assertEqual(strip_quoted_reply(body), "Done.")

    def test_outlook_header_block_and_its_rule_are_cut(self):
        body = "Done.\n\n________________________________\nFrom: Support <s@ex>\nSent: Monday\nTo: me\n\nold"
        self.assertEqual(strip_quoted_reply(body), "Done.")

    def test_signature_above_the_quote_is_kept(self):
        body = "Done.\n\n-- \nAlice\n\nOn Mon, Bob wrote:\n> old"
        self.assertEqual(strip_quoted_reply(body), "Done.\n\n-- \nAlice")

    def test_lookalike_lines_do_not_cut(self):
        body = "On Monday the server wrote logs\n----------\nFrom: the console\nindented  text"
        self.assertEqual(strip_quoted_reply(body), body)

    def test_nothing_above_the_marker_keeps_the_whole_body(self):
        body = "On Mon, Bob wrote:\n> the only content"
        self.assertEqual(strip_quoted_reply(body), body)


class TestIngestBodies(TestCase):
    def test_html_only_mail_becomes_readable_text(self):
        """The issue's repro: style contents and entities used to reach the ticket."""
        html = "<html><head><style>.x{}</style></head><body><p>Printer&nbsp;is down &amp; jammed</p><p>Room 4</p></body></html>"
        result = ingest_email(_raw_html_only(html))
        self.assertEqual(result["message"].body, "Printer is down & jammed\n\nRoom 4")
        self.assertEqual(result["ticket"].description, "Printer is down & jammed\n\nRoom 4")

    def test_reply_onto_a_ticket_drops_quoted_history(self):
        ticket = Ticket.objects.create(
            title="Existing",
            description="desc",
            created_by=User.objects.create_user("u", "u@ex.com", "x"),
        )
        body = "Works now.\n\nOn Mon, Support wrote:\n> Try restarting it."
        result = ingest_email(
            _raw(sender="u@ex.com", subject=f"[#{ticket.pk}] Re: Existing", body=body)
        )
        self.assertEqual(result["status"], "appended")
        self.assertEqual(result["message"].body, "Works now.")

    def test_new_ticket_keeps_a_forwarded_message(self):
        body = "See below.\n\n-----Original Message-----\nFrom: Vendor\nSent: Monday\n\nYour invoice is overdue."
        result = ingest_email(_raw(body=body, mid="<fwd@ex>"))
        self.assertEqual(result["status"], "created")
        self.assertIn("Your invoice is overdue.", result["message"].body)
        self.assertIn("Your invoice is overdue.", result["ticket"].description)

    def test_plain_text_indentation_is_kept(self):
        body = "Log:\n    Traceback (most recent call last):\n      File x"
        result = ingest_email(_raw(body=body, mid="<ind@ex>"))
        self.assertIn("    Traceback", result["message"].body)


class TestTicketInbox(TestCase):
    """The inbox a ticket arrived on is recorded and used for replies (#13)."""

    def _inbox(self, name, addr, default=False):
        return Inbox.objects.create(name=name, email_address=addr, is_default=default, active=True)

    def test_ingested_ticket_records_its_inbox(self):
        inbox_a = self._inbox("A", "a@jackil.local")
        result = ingest_email(_raw(sender="cust@ex.com", subject="Hello"), inbox=inbox_a)
        self.assertEqual(result["status"], "created")
        self.assertEqual(result["ticket"].inbox_id, inbox_a.pk)

    def test_reply_sent_from_ticket_inbox_not_default(self):
        inbox_a = self._inbox("A", "a@jackil.local")
        self._inbox("B", "b@jackil.local", default=True)
        result = ingest_email(_raw(sender="cust@ex.com", subject="Hello"), inbox=inbox_a)
        ticket = result["ticket"]

        msg = TicketMessage.objects.create(
            ticket=ticket, kind="reply", body="We can help.", is_public=True
        )
        self.assertTrue(send_ticket_reply(msg))

        row = OutboundEmail.objects.get(message=msg)
        self.assertEqual(row.inbox_id, inbox_a.pk)
        process_due()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("a@jackil.local", mail.outbox[0].from_email)
        self.assertNotIn("b@jackil.local", mail.outbox[0].from_email)

    def test_ticket_without_inbox_falls_back_to_default(self):
        self._inbox("B", "b@jackil.local", default=True)
        user = User.objects.create_user("u2", "u2@ex.com", "x")
        ticket = Ticket.objects.create(title="No inbox", description="d", created_by=user)
        self.assertIsNone(ticket.inbox_id)

        msg = TicketMessage.objects.create(ticket=ticket, kind="reply", body="Hi", is_public=True)
        self.assertTrue(send_ticket_reply(msg))

        row = OutboundEmail.objects.get(message=msg)
        self.assertEqual(row.inbox.email_address, "b@jackil.local")
        process_due()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("b@jackil.local", mail.outbox[0].from_email)

    def test_threaded_reply_backfills_missing_inbox(self):
        inbox_b = self._inbox("B", "b@jackil.local", default=True)
        user = User.objects.create_user("u3", "u3@ex.com", "x")
        ticket = Ticket.objects.create(
            title="Web ticket",
            description="d",
            created_by=user,
            requester_email="u3@ex.com",
        )
        self.assertIsNone(ticket.inbox_id)

        to = f"support+t-{ticket.reply_token}@jackil.local"
        result = ingest_email(_raw(sender="u3@ex.com", to=to, mid="<thr@ex>"), inbox=inbox_b)
        self.assertEqual(result["status"], "appended")
        ticket.refresh_from_db()
        self.assertEqual(ticket.inbox_id, inbox_b.pk)

    def test_threaded_reply_keeps_an_already_recorded_inbox(self):
        inbox_a = self._inbox("A", "a@jackil.local")
        inbox_c = self._inbox("C", "c@jackil.local", default=True)
        user = User.objects.create_user("u4", "u4@ex.com", "x")
        ticket = Ticket.objects.create(
            title="Already routed",
            description="d",
            created_by=user,
            requester_email="u4@ex.com",
            inbox=inbox_a,
        )

        to = f"support+t-{ticket.reply_token}@jackil.local"
        result = ingest_email(_raw(sender="u4@ex.com", to=to, mid="<keep@ex>"), inbox=inbox_c)
        self.assertEqual(result["status"], "appended")
        ticket.refresh_from_db()
        self.assertEqual(ticket.inbox_id, inbox_a.pk)

    def test_reply_skips_a_ticket_inbox_that_was_switched_off(self):
        inbox_a = self._inbox("A", "a@jackil.local")
        inbox_b = self._inbox("B", "b@jackil.local", default=True)
        result = ingest_email(_raw(sender="cust@ex.com", subject="Hello"), inbox=inbox_a)
        inbox_a.active = False
        inbox_a.save(update_fields=["active"])
        ticket = Ticket.objects.get(pk=result["ticket"].pk)
        msg = TicketMessage.objects.create(ticket=ticket, kind="reply", body="Hi", is_public=True)
        self.assertTrue(send_ticket_reply(msg))
        self.assertEqual(OutboundEmail.objects.get(message=msg).inbox_id, inbox_b.pk)


class TestInboxRoutingDefaults(TestCase):
    """Per-inbox routing defaults (phase 46.1): new email tickets inherit
    department, priority and assignee from the inbox that received them."""

    def setUp(self):
        self.dept = Department.objects.create(name="Hardware")
        self.agent = User.objects.create_user("agent1", "agent1@ex.com", "x", role="agent")
        self.inbox = Inbox.objects.create(
            name="Support",
            email_address="support@jackil.local",
            default_department=self.dept,
            default_priority="high",
            default_assignee=self.agent,
        )

    def test_new_ticket_gets_inbox_routing(self):
        result = ingest_email(
            _raw(sender="newperson@example.com", subject="Broken printer", mid="<rt1@ex>"),
            inbox=self.inbox,
        )
        self.assertEqual(result["status"], "created")
        ticket = result["ticket"]
        self.assertEqual(ticket.department_id, self.dept.pk)
        self.assertEqual(ticket.priority, "high")
        self.assertEqual(ticket.assigned_to_id, self.agent.pk)
        self.assertEqual(list(ticket.assigned_users.all()), [self.agent])
        self.assertTrue(self.agent.notifications.filter(ticket=ticket).exists())

    def test_threaded_reply_does_not_change_routing(self):
        billing = Department.objects.create(name="Billing")
        ticket = Ticket.objects.create(
            title="Existing",
            description="desc",
            created_by=User.objects.create_user("u", "u@ex.com", "x"),
            requester_email="u@ex.com",
            department=billing,
            priority="low",
        )
        to = f"support+t-{ticket.reply_token}@jackil.local"
        result = ingest_email(_raw(sender="u@ex.com", to=to, mid="<rt2@ex>"), inbox=self.inbox)
        self.assertEqual(result["status"], "appended")
        ticket.refresh_from_db()
        self.assertEqual(ticket.department_id, billing.pk)
        self.assertEqual(ticket.priority, "low")
        self.assertIsNone(ticket.assigned_to_id)

    def test_a_demoted_or_deactivated_assignee_is_not_used(self):
        self.agent.role = "customer"
        self.agent.save(update_fields=["role"])
        result = ingest_email(_raw(sender="d1@ex.com", mid="<rt4@ex>"), inbox=self.inbox)
        self.assertIsNone(result["ticket"].assigned_to_id)
        self.assertEqual(result["ticket"].department_id, self.dept.pk)

        self.agent.role = "agent"
        self.agent.is_active = False
        self.agent.save(update_fields=["role", "is_active"])
        self.inbox.refresh_from_db()
        result = ingest_email(_raw(sender="d2@ex.com", mid="<rt5@ex>"), inbox=self.inbox)
        self.assertIsNone(result["ticket"].assigned_to_id)

    def test_inbox_without_defaults_leaves_ticket_unchanged(self):
        plain = Inbox.objects.create(name="Plain", email_address="plain@jackil.local")
        result = ingest_email(_raw(sender="p@ex.com", mid="<rt3@ex>"), inbox=plain)
        self.assertEqual(result["status"], "created")
        ticket = result["ticket"]
        self.assertIsNone(ticket.department_id)
        self.assertEqual(ticket.priority, "medium")
        self.assertIsNone(ticket.assigned_to_id)
