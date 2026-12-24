"""The HTML part of a reply."""

from django.core import mail
from django.test import TestCase, override_settings

from apps.accounts.models import User
from apps.inbox.email_service import process_due, send_ticket_reply
from apps.inbox.models import Inbox, OutboundEmail
from apps.tickets.models import Ticket, TicketMessage


@override_settings(
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    SITE_URL="https://support.example.com",
)
class HtmlReplyTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user("agent", "agent@example.com", "test", role="agent")
        self.inbox = Inbox.objects.create(
            name="Support",
            email_address="support@acme.com",
            signature="Acme <Help>\nhttps://acme.example",
            is_default=True,
            active=True,
        )
        self.ticket = Ticket.objects.create(
            title="Printer", description="x", requester_email="cust@example.com"
        )

    def sent(self, body):
        message = TicketMessage.objects.create(
            ticket=self.ticket, author=self.agent, kind="reply", body=body, is_public=True
        )
        self.assertTrue(send_ticket_reply(message))
        process_due()
        email = mail.outbox.pop()
        html, mimetype = email.alternatives[0]
        self.assertEqual((mimetype, len(email.alternatives)), ("text/html", 1))
        self.assertEqual(email.message().get_content_type(), "multipart/alternative")
        return email.body, html

    def test_both_parts_say_the_same(self):
        text, html = self.sent("Hello,\n\nsee https://example.com/a?b=1&c=2\nBye")
        self.assertEqual(
            text,
            "Hello,\n\nsee https://example.com/a?b=1&c=2\nBye\n\n--\n"
            "Acme <Help>\nhttps://acme.example",
        )
        self.assertIn("<p>Hello,</p>", html)
        self.assertIn('href="https://example.com/a?b=1&amp;c=2"', html)
        self.assertIn('href="https://acme.example"', html)
        self.assertIn("Acme &lt;Help&gt;<br>", html)

    def test_markup_somebody_typed_stays_text(self):
        for typed in (
            "<script>alert(1)</script>",
            '<img src=x onerror="alert(1)">',
            'https://example.com/"onmouseover="alert(1)',
            "javascript:alert(1)",
        ):
            with self.subTest(typed):
                text, html = self.sent(typed)
                self.assertTrue(text.startswith(typed))
                self.assertNotIn("<script", html)
                self.assertNotIn("<img", html)
                self.assertNotIn('"onmouseover=', html)
                self.assertNotIn('href="javascript', html)

    def test_only_somebody_with_an_account_gets_a_link_to_the_ticket(self):
        url = f"https://support.example.com/tickets/{self.ticket.pk}/"
        self.assertNotIn(url, self.sent("Hi")[1])
        Ticket.objects.filter(pk=self.ticket.pk).update(created_by=self.agent)
        self.ticket.refresh_from_db()
        text, html = self.sent("Hi")
        self.assertIn(f'href="{url}"', html)
        self.assertNotIn(url, text)

    def test_the_html_waits_in_the_outbox_with_the_text(self):
        self.sent("Hi")
        self.assertIn("<p>Hi</p>", OutboundEmail.objects.get().html_body)
