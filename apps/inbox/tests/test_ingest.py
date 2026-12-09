from email.message import EmailMessage
from email.mime.base import MIMEBase
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from apps.accounts.models import User
from apps.inbox.ingest import (
    find_ticket,
    get_or_create_requester,
    html_to_text,
    ingest_email,
    parse_email,
    strip_quoted_reply,
)
from apps.tickets.models import Ticket, TicketMessage


def _raw(
    sender="a@ex.com",
    to="support@jackil.local",
    subject="Help",
    body="hi",
    mid="<m1@ex>",
    in_reply_to="",
    cc="",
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
    m.set_content(body)
    return m.as_bytes()


def _raw_with_attachment(
    sender="a@ex.com", to="support@jackil.local", filename="file.txt", content=b"hello"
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
