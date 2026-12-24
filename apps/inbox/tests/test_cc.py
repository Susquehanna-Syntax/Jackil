from unittest.mock import patch

from django.contrib.messages import get_messages
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.inbox.email_service import process_due, send_ticket_reply
from apps.inbox.ingest import ingest_email
from apps.inbox.models import Inbox, OutboundEmail
from apps.inbox.tests.test_ingest import _raw
from apps.inbox.tests.test_oauth import MicrosoftCase
from apps.tickets.models import Ticket, TicketMessage


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class OutboundCCTests(TestCase):
    def setUp(self):
        self.inbox = Inbox.objects.create(
            name="Support",
            email_address="support@acme.com",
            is_default=True,
            active=True,
        )
        self.requester = User.objects.create_user(
            username="requester", email="requester@example.com", password="pw"
        )
        self.agent = User.objects.create_user(
            username="agent", email="agent@example.com", password="pw", role="agent"
        )
        self.ticket = Ticket.objects.create(
            title="CC test",
            description="Description",
            created_by=self.requester,
            requester_email=self.requester.email,
        )

    def _reply(self, **kwargs):
        return TicketMessage.objects.create(
            ticket=self.ticket,
            author=self.agent,
            kind="reply",
            body="A reply",
            is_public=True,
            **kwargs,
        )

    def _ingest(self, mid, cc=""):
        return ingest_email(
            _raw(
                sender=self.requester.email,
                to=self.inbox.reply_to_address(self.ticket),
                mid=mid,
                cc=cc,
            ),
            self.inbox,
        )

    def test_cc_leaves_out_ours_the_requester_and_what_is_no_address(self):
        cc = (
            "Support <support@acme.com>, support+t-abc@acme.com, "
            "Requester <requester@example.com>, Other <Other@Example.com>, "
            "other@example.com, undisclosed-recipients:;, broken@"
        )
        self.assertEqual(self._ingest("<cc@example.com>", cc)["message"].cc, "other@example.com")

    def test_inbound_cc_stored_on_ticket_and_message(self):
        result = self._ingest("<cc-inbound@example.com>", "Other@Example.com")
        result["ticket"].refresh_from_db()
        self.assertEqual(result["ticket"].cc, "other@example.com")
        self.assertEqual(result["message"].cc, "other@example.com")

    def test_reply_copies_persistent_cc(self):
        self.ticket.cc = "other@example.com, support@acme.com, requester@example.com"
        self.ticket.save()
        message = self._reply()
        with patch.object(EmailMultiAlternatives, "send", autospec=True) as send:
            self.assertTrue(send_ticket_reply(message))
            process_due()
        sent_email = send.call_args.args[0]
        self.assertEqual(sent_email.cc, ["other@example.com"])

    def test_bcc_not_in_headers(self):
        message = self._reply(bcc="secret@example.com, support@acme.com")
        self.assertTrue(send_ticket_reply(message))
        row = OutboundEmail.objects.get()
        self.assertEqual(row.bcc, ["secret@example.com"])
        process_due()
        sent_email = mail.outbox[0]
        self.assertEqual(sent_email.bcc, ["secret@example.com"])
        self.assertIn("secret@example.com", sent_email.recipients())
        self.assertIsNone(sent_email.message().get("Bcc"))
        self.assertNotIn("Bcc", sent_email.extra_headers)

    def test_customer_post_ignores_bcc(self):
        self.client.force_login(self.requester)
        response = self.client.post(
            reverse("tickets:ticket_detail", args=[self.ticket.pk]),
            {
                "action": "message",
                "body": "Customer reply",
                "message_kind": "reply",
                "cc": "Other@Example.com",
                "bcc": "not-an-email",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.cc, "other@example.com")
        message = self.ticket.messages.latest("created_at")
        self.assertEqual(message.body, "Customer reply")
        self.assertEqual(message.bcc, "")

    def test_invalid_cc_refuses_post(self):
        self.ticket.cc = "existing@example.com"
        self.ticket.save()
        self.client.force_login(self.agent)
        response = self.client.post(
            reverse("tickets:ticket_detail", args=[self.ticket.pk]),
            {
                "action": "message",
                "body": "Must not be posted",
                "message_kind": "reply",
                "cc": "not-an-email",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(self.ticket.messages.filter(body="Must not be posted").exists())
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.cc, "existing@example.com")
        self.assertTrue(
            any(message.level_tag == "error" for message in get_messages(response.wsgi_request))
        )

    def test_duplicate_cc_merged(self):
        self.ticket.cc = "existing@example.com"
        self.ticket.save()
        self._ingest("<cc-one@example.com>", "Other@Example.com")
        self._ingest("<cc-two@example.com>", "other@example.com, Third@Example.com")
        self.ticket.refresh_from_db()
        self.assertEqual(
            self.ticket.cc, "existing@example.com, other@example.com, third@example.com"
        )

    def test_a_forged_sender_cannot_add_themselves(self):
        """The number in a subject is guessable and From is what the sender says."""
        result = ingest_email(
            _raw(
                sender=self.requester.email,
                to="support@acme.com",
                subject=f"[{self.ticket.display_key}] hello",
                cc="spy@evil.example",
            ),
            self.inbox,
        )
        self.assertEqual(result["ticket"], self.ticket)
        self.assertEqual(result["message"].cc, "spy@evil.example")
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.cc, "")
        self.assertTrue(send_ticket_reply(self._reply()))
        self.assertEqual(OutboundEmail.objects.get().cc, [])

    def test_a_reply_to_our_email_can_add_people(self):
        sent = self._reply(message_id="<ours@acme.com>")
        ingest_email(
            _raw(
                sender=self.requester.email,
                to="support@acme.com",
                in_reply_to=sent.message_id,
                cc="other@example.com",
            ),
            self.inbox,
        )
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.cc, "other@example.com")

    def test_whom_a_new_ticket_copied_is_for_staff_to_add(self):
        """Its From may be forged by the person on CC, who would get the answer."""
        raw = _raw(sender=self.requester.email, to="support@acme.com", cc="other@example.com")
        ticket = ingest_email(raw, self.inbox)["ticket"]
        self.assertEqual(ticket.cc, "")
        url = reverse("tickets:ticket_detail", args=[ticket.pk])
        offer = 'data-addresses="other@example.com"'
        self.client.force_login(self.requester)
        self.assertNotContains(self.client.get(url), offer)
        self.client.force_login(self.agent)
        self.assertContains(self.client.get(url), offer)
        ticket.cc = "other@example.com"
        ticket.save()
        self.assertNotContains(self.client.get(url), offer)

    def test_colleagues_and_autoresponders_add_nobody(self):
        to = self.inbox.reply_to_address(self.ticket)
        for mid, sender, headers in (
            ("<a@x>", self.agent.email, ()),
            ("<b@x>", self.requester.email, (("Auto-Submitted", "auto-replied"),)),
        ):
            raw = _raw(sender=sender, to=to, mid=mid, cc="other@example.com", headers=headers)
            self.assertEqual(ingest_email(raw, self.inbox)["ticket"], self.ticket)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.cc, "")

    def test_the_list_does_not_grow_without_end(self):
        for start in (0, 15):
            many = ", ".join(f"p{n}@example.com" for n in range(start, start + 15))
            self._ingest(f"<{start}@x>", many)
        self.ticket.refresh_from_db()
        self.assertEqual(len(self.ticket.cc.split(", ")), 20)

    def post(self, user, **fields):
        self.client.force_login(user)
        url = reverse("tickets:ticket_detail", args=[self.ticket.pk])
        data = {"action": "message", "body": "Hello", "message_kind": "reply", **fields}
        return self.client.post(url, data, follow=True)

    def test_an_agent_sends_to_everyone_on_the_form(self):
        self.post(self.agent, cc="A@x.example, b@x.example,a@x.example", bcc="boss@x.example")
        row = OutboundEmail.objects.get()
        self.assertEqual((row.cc, row.bcc), (["a@x.example", "b@x.example"], ["boss@x.example"]))
        message = self.ticket.messages.get(kind="reply")
        self.assertEqual((message.cc, message.bcc), ("a@x.example, b@x.example", "boss@x.example"))
        self.post(self.agent, cc="")
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.cc, "")

    def test_only_staff_see_bcc(self):
        self.post(self.agent, cc="a@x.example", bcc="boss@x.example")
        url = reverse("tickets:ticket_detail", args=[self.ticket.pk])
        self.assertContains(self.client.get(url), "boss@x.example")
        self.client.force_login(self.requester)
        page = self.client.get(url)
        self.assertContains(page, "a@x.example")
        self.assertNotContains(page, "boss@x.example")
        self.assertNotContains(page, 'name="bcc"')

    def test_a_note_ignores_both_fields(self):
        self.post(self.agent, message_kind="note", cc="a@x.example", bcc="wrong")
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.cc, "")
        self.assertEqual(self.ticket.messages.get().bcc, "")

    def test_too_many_addresses_are_refused(self):
        many = ",".join(f"p{n}@example.com" for n in range(21))
        self.assertContains(self.post(self.agent, cc=many), "At most 20 addresses")
        self.assertFalse(self.ticket.messages.exists())


class MicrosoftBccTests(MicrosoftCase):
    def test_graph_is_told_the_bcc_in_the_email(self):
        """It has no other place to name a recipient of a MIME email."""
        ticket = Ticket.objects.create(
            title="T", description="d", requester_email="sue@x.example", cc="a@x.example"
        )
        self._inbox()
        send_ticket_reply(
            TicketMessage.objects.create(ticket=ticket, kind="reply", body="b", bcc="c@x.example")
        )
        process_due()
        _, sent = self.microsoft.sent[0]
        self.assertEqual((sent["Cc"], sent["Bcc"]), ("a@x.example", "c@x.example"))
