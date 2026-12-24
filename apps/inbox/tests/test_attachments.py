from unittest.mock import patch

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse, set_script_prefix

from apps.accounts.models import User
from apps.inbox.email_service import _build_message, process_due, send_ticket_reply
from apps.inbox.models import Inbox
from apps.tenancy.models import Organization
from apps.tickets.models import Attachment, Ticket, TicketMessage
from apps.tickets.services import AttachmentTooLarge, add_attachments


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    SITE_URL="https://support.example.com",
)
class ReplyAttachmentTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("agent", "agent@example.com", "test", role="agent")
        self.inbox = Inbox.objects.create(
            name="Support",
            email_address="support@acme.com",
            is_default=True,
            active=True,
        )
        self.ticket = Ticket.objects.create(
            title="Printer on fire",
            description="It burns",
            created_by=self.user,
            requester_email="cust@example.com",
        )
        self.reply = TicketMessage.objects.create(
            ticket=self.ticket,
            author=self.user,
            kind="reply",
            body="We unplugged it.",
            is_public=True,
        )

    def _attach(self, message, name, content, content_type="text/plain"):
        return Attachment.objects.create(
            ticket=self.ticket,
            message=message,
            file=SimpleUploadedFile(name, content, content_type=content_type),
            original_name=name,
            content_type=content_type,
            size=len(content),
        )

    def test_reply_attachments_sent(self):
        self._attach(self.reply, "first.txt", b"first")
        self._attach(self.reply, "second.txt", b"second", "application/octet-stream")

        self.assertTrue(send_ticket_reply(self.reply))
        process_due()

        self.assertEqual(len(mail.outbox), 1)
        attachments = mail.outbox[0].attachments
        self.assertEqual([item[0] for item in attachments], ["first.txt", "second.txt"])
        self.assertEqual(attachments[0][1], "first")
        self.assertEqual(attachments[1][1], b"second")
        self.assertEqual(attachments[1][2], "application/octet-stream")

    @override_settings(OUTBOUND_ATTACHMENT_BUDGET=5)
    def test_total_over_budget_links_overflow_files(self):
        self._attach(self.reply, "small.txt", b"123")
        self._attach(self.reply, "large.txt", b"4567")

        self.assertTrue(send_ticket_reply(self.reply))
        process_due()

        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual([item[0] for item in email.attachments], ["small.txt"])
        self.assertIn("large.txt", email.body)
        self.assertIn(reverse("tickets:ticket_detail", args=[self.ticket.pk]), email.body)
        self.assertIn("https://support.example.com", email.body)

    @override_settings(OUTBOUND_ATTACHMENT_BUDGET=1)
    def test_the_link_is_the_organizations_own_address(self):
        organization = Organization.objects.create(
            name="Acme", slug="acme", ticket_key_prefix="ACM"
        )
        path = reverse("tickets:ticket_detail", args=[self.ticket.pk])
        self._attach(self.reply, "large.txt", b"4567")
        Ticket.objects.filter(pk=self.ticket.pk).update(organization=organization)
        for domain, start in (
            (None, "https://support.example.com/o/acme"),
            ("help.acme.com", "https://help.acme.com"),
        ):
            organization.custom_domain = domain
            organization.save()
            reply = TicketMessage.objects.get(pk=self.reply.pk)
            set_script_prefix("/o/elsewhere/")  # as while serving another organization's page
            try:
                email = _build_message(reply, self.inbox, "cust@example.com")
            finally:
                set_script_prefix("/")
            self.assertIn(f"large.txt: {start}{path}", email.body)

    def test_a_malformed_type_from_the_browser_does_not_stop_the_reply(self):
        self._attach(self.reply, "odd.bin", b"\x00\x01", "nonsense")
        send_ticket_reply(self.reply)
        process_due()
        self.assertEqual(mail.outbox[0].attachments[0][2], "application/octet-stream")

    def test_a_microsoft_inbox_attaches_less(self):
        self._attach(self.reply, "small.txt", b"123")
        self._attach(self.reply, "large.txt", b"4567")
        with (
            patch.object(Inbox, "uses_microsoft", True),
            patch("apps.inbox.email_service.GRAPH_ATTACHMENT_BUDGET", 3),
        ):
            email = _build_message(self.reply, self.inbox, "cust@example.com")
        self.assertEqual([item[0] for item in email.attachments], ["small.txt"])
        self.assertIn("large.txt", email.body)

    def test_incoming_attachments_not_resent(self):
        incoming = TicketMessage.objects.create(
            ticket=self.ticket,
            kind="incoming_email",
            body="Customer inquiry",
            is_public=True,
        )
        self._attach(incoming, "incoming.txt", b"customer file")
        self._attach(None, "ticket.txt", b"ticket file")

        self.assertTrue(send_ticket_reply(self.reply))
        process_due()

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].attachments, [])

    def test_per_file_limit_still_enforced_at_upload(self):
        with override_settings(MAX_ATTACHMENT_SIZE=3):
            with self.assertRaises(AttachmentTooLarge):
                add_attachments(
                    self.ticket,
                    self.reply,
                    [SimpleUploadedFile("too-big.txt", b"1234")],
                )
        self.assertEqual(self.reply.attachments.count(), 0)
