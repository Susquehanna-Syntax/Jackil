from email.message import EmailMessage
from email.mime.base import MIMEBase
from unittest.mock import patch

from django.core import mail
from django.test import TestCase, override_settings

from apps.accounts.models import User
from apps.inbox.ingest import (
    find_ticket,
    get_or_create_requester,
    ingest_email,
    is_automatic_reply,
    parse_email,
)
from apps.inbox.models import Inbox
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


class TestPollInboxCommand(TestCase):
    @patch("apps.inbox.management.commands.poll_inbox.Command._poll_one")
    def test_no_inboxes_no_output(self, mock_poll):
        from django.core.management import call_command

        mock_poll.return_value = 0
        call_command("poll_inbox")
        mock_poll.assert_not_called()

    @patch("apps.inbox.management.commands.poll_inbox.Command._poll_one")
    def test_polls_active_inboxes_with_host(self, mock_poll):
        from django.core.management import call_command

        from apps.inbox.models import Inbox

        Inbox.objects.create(
            name="Test",
            email_address="test@jackil.local",
            active=True,
            imap_host="mail.test.com",
            imap_port=993,
            imap_use_ssl=True,
            imap_password="pass",
        )
        mock_poll.return_value = 3
        call_command("poll_inbox")
        mock_poll.assert_called()
        inbox = Inbox.objects.first()
        self.assertIn("ok: 3 message(s)", inbox.last_poll_status)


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
        ingest_email(
            _raw(
                sender="customer@example.com",
                to=inbox.reply_to_address(ticket),
                subject="Still broken",
            )
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "open")

    @override_settings(MAX_ATTACHMENT_SIZE=10)
    def test_skipped_attachment_is_noted_on_the_message(self):
        result = ingest_email(_raw_with_attachment(filename="big.bin", content=b"x" * 11))
        self.assertIn("Attachment not imported: big.bin (11 bytes)", result["message"].body)
