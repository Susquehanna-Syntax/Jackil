import hashlib
from email.message import EmailMessage
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from apps.inbox.ingest import ingest_email, parse_email, strip_quoted_reply

from .test_ingest import _raw, _raw_with_attachment


class ParseEmailPinnedTests(SimpleTestCase):
    def test_optional_headers_and_content_hash_are_pinned(self):
        message = EmailMessage()
        message["From"] = "Sender <FROM@EX.COM>"
        message["To"] = "to@example.com"
        message["Cc"] = "CC@EX.COM"
        message["Delivered-To"] = "delivered@example.com"
        message["Subject"] = "Help"
        message["In-Reply-To"] = "<prev@ex.com>"
        message["References"] = "<ref@ex.com>"
        message["Auto-Submitted"] = "auto-replied"
        message["Precedence"] = "list"
        message["X-Autoreply"] = "yes"
        message["Return-Path"] = "<>"
        message.set_content(" body \n")
        raw = message.as_bytes()

        parsed = parse_email(raw)

        self.assertEqual(parsed["from_name"], "Sender")
        self.assertEqual(parsed["from_addr"], "from@ex.com")
        self.assertEqual(parsed["to_headers"], "to@example.com CC@EX.COM delivered@example.com")
        self.assertEqual(parsed["cc"], ["cc@ex.com"])
        self.assertEqual(parsed["subject"], "Help")
        self.assertEqual(parsed["message_id"], "sha256:" + hashlib.sha256(raw).hexdigest())
        self.assertEqual(parsed["in_reply_to"], "<prev@ex.com>")
        self.assertEqual(parsed["references"], "<ref@ex.com>")
        self.assertEqual(parsed["body"], "body")
        self.assertEqual(parsed["attachments"], [])
        self.assertEqual(parsed["auto_submitted"], "auto-replied")
        self.assertEqual(parsed["precedence"], "list")
        self.assertEqual(parsed["x_autoreply"], "yes")
        self.assertEqual(parsed["return_path"], "<>")

    def test_plain_body_wins_and_unnamed_attachments_are_ignored(self):
        message = MIMEMultipart()
        message["From"] = "a@ex.com"
        message["To"] = "b@ex.com"
        message.attach(MIMEText("plain text", "plain"))
        message.attach(MIMEText("<p>html text</p>", "html"))
        attachment = MIMEBase("application", "octet-stream")
        attachment.set_payload(b"ignored")
        attachment.add_header("Content-Disposition", "attachment")
        message.attach(attachment)

        parsed = parse_email(message.as_bytes())

        self.assertEqual(parsed["body"], "plain text")
        self.assertEqual(parsed["attachments"], [])

    def test_text_attachment_payload_is_encoded_as_utf8(self):
        message = MIMEMultipart()
        message["From"] = "a@ex.com"
        message["To"] = "b@ex.com"
        message.attach(MIMEText("body", "plain"))
        attachment = MIMEText("héllo", "plain")
        attachment.add_header("Content-Disposition", "attachment", filename="note.txt")
        message.attach(attachment)

        parsed = parse_email(message.as_bytes())

        self.assertEqual(len(parsed["attachments"]), 1)
        self.assertEqual(parsed["attachments"][0]["content"], "héllo".encode())

    def test_body_read_failure_returns_an_empty_body(self):
        class BrokenMessage:
            def get(self, name, default=""):
                return default

            def get_all(self, name, default=None):
                return default

            def get_body(self, preferencelist):
                raise ValueError("broken body")

            def iter_attachments(self):
                return iter(())

        with patch("apps.inbox.ingest.message_from_bytes", return_value=BrokenMessage()):
            parsed = parse_email(b"raw")

        self.assertEqual(parsed["body"], "")
        self.assertEqual(parsed["attachments"], [])


class StripQuotedReplyPinnedTests(SimpleTestCase):
    def test_outlook_date_header_with_blank_line_is_cut(self):
        body = "Done.\n\nFrom: Support\n\nDate: Monday\n> old"
        self.assertEqual(strip_quoted_reply(body), "Done.")

    def test_rule_above_attribution_is_removed(self):
        body = "Done.\n-----\nOn Monday, Bob wrote:\n> old"
        self.assertEqual(strip_quoted_reply(body), "Done.")

    def test_unmarked_and_empty_bodies_are_stripped(self):
        self.assertEqual(strip_quoted_reply("  Done. \n"), "Done.")
        self.assertEqual(strip_quoted_reply(None), "")


class IngestEmailPinnedTests(TestCase):
    def test_duplicate_check_wins_over_missing_sender(self):
        first = ingest_email(_raw(mid="<both-faults@ex>"))
        self.assertEqual(first["status"], "created")

        result = ingest_email(_raw(sender="", mid="<both-faults@ex>"))

        self.assertEqual(result, {"status": "duplicate", "ticket": None, "message": None})

    def test_empty_body_gets_attachment_note_without_extra_blank_lines(self):
        raw = _raw_with_attachment(content=b"x" * 11).replace(b"body text", b"")
        with self.settings(MAX_ATTACHMENT_SIZE=10):
            result = ingest_email(raw)

        self.assertEqual(
            result["message"].body,
            "[Attachment not imported: file.txt (11 bytes) is over the 10-byte limit]",
        )
