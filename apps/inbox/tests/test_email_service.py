from types import SimpleNamespace

from django.core import mail
from django.db import connection
from django.test import TestCase, override_settings

from apps.accounts.models import User
from apps.inbox.email_service import process_due, send_ticket_reply
from apps.inbox.models import Inbox
from apps.tenancy.models import Organization
from apps.tickets.models import Ticket, TicketMessage


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class InboxTests(TestCase):
    def test_get_connection_uses_decrypted_password(self):
        inbox = Inbox.objects.create(
            name="SMTP",
            email_address="smtp@acme.com",
            smtp_host="mail.acme.com",
            smtp_username="user",
            smtp_password="p@ss",
        )
        # values_list() decrypts in this Django, so check the raw column.
        with connection.cursor() as cur:
            cur.execute(
                f"SELECT smtp_password FROM {Inbox._meta.db_table} WHERE id = %s", [inbox.pk]
            )
            raw = cur.fetchone()[0]
        self.assertTrue(raw.startswith("enc1:"))
        self.assertNotEqual(raw, "p@ss")
        # Load through from_db_value, then the connection must get plaintext.
        inbox.refresh_from_db()
        self.assertEqual(inbox.get_connection().password, "p@ss")

    def test_reply_to_address(self):
        inbox = Inbox(email_address="support@acme.com", name="Support")
        ticket = SimpleNamespace(pk=42, reply_token="0123456789abcdef")
        self.assertEqual(inbox.reply_to_address(ticket), "support+t-0123456789abcdef@acme.com")

    def test_get_default_prefers_is_default(self):
        Inbox.objects.create(
            name="Default", email_address="default@acme.com", is_default=True, active=True
        )
        Inbox.objects.create(
            name="Other", email_address="other@acme.com", is_default=False, active=True
        )
        default = Inbox.get_default(Organization.default())
        self.assertEqual(default.email_address, "default@acme.com")

    def test_send_ticket_reply_sends_email(self):
        user = User.objects.create_user(
            username="tester",
            email="tester@example.com",
            password="test",
        )
        Inbox.objects.create(
            name="Support",
            email_address="support@acme.com",
            is_default=True,
            active=True,
        )
        ticket = Ticket.objects.create(
            title="Test ticket",
            description="Test description",
            created_by=user,
        )

        msg = TicketMessage.objects.create(
            ticket=ticket,
            author=user,
            kind="reply",
            body="Your issue is resolved.",
            is_public=True,
        )
        result = send_ticket_reply(msg)
        self.assertTrue(result)
        process_due()
        self.assertEqual(len(mail.outbox), 1)
        self.assertRegex(ticket.key, r"^TKT-\d+$")
        self.assertEqual(mail.outbox[0].subject, f"[{ticket.key}] Test ticket")
        self.assertEqual(mail.outbox[0].to, [user.email])
        msg.refresh_from_db()
        self.assertEqual(msg.email_status, "sent")

    def test_outbound_subject_threads_back_inbound(self):
        """The subject we send is one our own inbound parser threads back."""
        from apps.inbox.ingest import find_ticket, parse_email

        from .test_ingest import _raw

        user = User.objects.create_user(username="roundtrip", email="rt@example.com", password="x")
        Inbox.objects.create(
            name="Support",
            email_address="support@acme.com",
            is_default=True,
            active=True,
        )
        ticket = Ticket.objects.create(title="Round trip", description="d", created_by=user)
        msg = TicketMessage.objects.create(
            ticket=ticket, author=user, kind="reply", body="Done.", is_public=True
        )
        self.assertTrue(send_ticket_reply(msg))
        process_due()

        parsed = parse_email(
            _raw(sender=user.email, subject=mail.outbox[0].subject, mid="<rt-1@example.com>")
        )
        self.assertEqual(find_ticket(parsed), ticket)

    def test_send_ticket_reply_skips_without_recipient(self):
        Inbox.objects.create(
            name="Support",
            email_address="support@acme.com",
            is_default=True,
            active=True,
        )
        user_no_email = User.objects.create_user(username="noemail", email="", password="test")
        ticket = Ticket.objects.create(
            title="No email ticket",
            description="Test",
            created_by=user_no_email,
            requester_email="",
        )
        msg = TicketMessage.objects.create(
            ticket=ticket,
            author=user_no_email,
            kind="reply",
            body="Hello",
            is_public=True,
        )
        result = send_ticket_reply(msg)
        self.assertFalse(result)
        self.assertEqual(len(mail.outbox), 0)

    def test_reply_threads_onto_inbound(self):
        user = User.objects.create_user(
            username="threader",
            email="threader@example.com",
            password="test",
        )
        Inbox.objects.create(
            name="Support",
            email_address="support@acme.com",
            is_default=True,
            active=True,
        )
        ticket = Ticket.objects.create(
            title="Threaded ticket",
            description="Test",
            created_by=user,
        )
        inbound = TicketMessage.objects.create(
            ticket=ticket,
            kind="incoming_email",
            body="Customer inquiry",
            message_id="<inbound-123@example.com>",
            is_public=True,
        )
        reply_msg = TicketMessage.objects.create(
            ticket=ticket,
            author=user,
            kind="reply",
            body="We are looking into this.",
            is_public=True,
        )
        send_ticket_reply(reply_msg)
        process_due()
        self.assertEqual(len(mail.outbox), 1)
        sent_email = mail.outbox[0]
        self.assertIn("In-Reply-To", sent_email.extra_headers)
        self.assertEqual(sent_email.extra_headers["In-Reply-To"], inbound.message_id)
        self.assertEqual(
            sent_email.extra_headers["Reply-To"], f"support+t-{ticket.reply_token}@acme.com"
        )
