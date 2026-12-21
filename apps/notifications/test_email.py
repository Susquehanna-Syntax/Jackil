from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.inbox.ingest import find_ticket, ingest_email, parse_email
from apps.inbox.models import Inbox, OutboundEmail
from apps.inbox.tests.test_ingest import _raw
from apps.tickets.events import ticket_status_changed
from apps.tickets.models import Ticket
from apps.tickets.services import post_message, record_system_event


class EventEmailTests(TestCase):
    def setUp(self):
        self.inbox = Inbox.objects.create(
            name="Support", email_address="support@acme.com", is_default=True, active=True
        )
        self.agent = User.objects.create_user("agent1", "agent1@example.com", "pw", role="agent")
        self.requester = User.objects.create_user("cust", "cust@example.com", "pw")
        self.ticket = Ticket.objects.create(
            title="Printer on fire",
            description="It burns",
            created_by=self.requester,
            assigned_to=self.agent,
            requester_email="cust@example.com",
        )

    def _set_status(self, status, actor):
        self.ticket.status = status
        self.ticket.save(update_fields=["status"])
        ticket_status_changed.send(
            sender=Ticket, ticket=self.ticket, actor=actor, new_status=status
        )

    def test_resolve_emails_requester(self):
        self._set_status("resolved", self.agent)
        rows = OutboundEmail.objects.filter(to_addr="cust@example.com")
        self.assertEqual(rows.count(), 1)
        self.assertIn(self.ticket.display_key, rows.get().subject)

    def test_close_emails_requester(self):
        self._set_status("closed", self.agent)
        rows = OutboundEmail.objects.filter(to_addr="cust@example.com")
        self.assertEqual(rows.count(), 1)
        self.assertIn(self.ticket.display_key, rows.get().subject)

    @override_settings(NOTIFY_STATUS_EMAILS=False)
    def test_status_emails_off_by_setting(self):
        self._set_status("resolved", self.agent)
        self.assertEqual(OutboundEmail.objects.count(), 0)

    def test_agent_public_reply_emails_requester(self):
        post_message(self.ticket, self.agent, "We unplugged it.", kind="reply")
        rows = OutboundEmail.objects.filter(to_addr="cust@example.com")
        self.assertEqual(rows.count(), 1)
        self.assertIn(self.ticket.display_key, rows.get().subject)

    def test_agent_note_sends_no_email(self):
        post_message(self.ticket, self.agent, "Suspected power supply.", kind="note")
        self.assertEqual(OutboundEmail.objects.count(), 0)

    def test_system_message_sends_no_email(self):
        record_system_event(self.ticket, self.agent, "Priority changed to critical.")
        self.assertEqual(OutboundEmail.objects.count(), 0)

    def test_customer_reply_emails_assignee(self):
        post_message(self.ticket, self.requester, "It is smoking again.", kind="reply")
        rows = OutboundEmail.objects.filter(to_addr="agent1@example.com")
        self.assertEqual(rows.count(), 1)
        self.assertIn(self.ticket.display_key, rows.get().subject)

    def test_no_self_email(self):
        # Staff resolving (and replying to) their own ticket gets no mail...
        own = Ticket.objects.create(
            title="My own ticket",
            description="...",
            created_by=self.agent,
            assigned_to=self.agent,
        )
        post_message(own, self.agent, "Fixed it myself.", kind="reply")
        # ...and neither does a customer on a ticket assigned to themselves.
        self.ticket.assigned_to = self.requester
        self.ticket.save(update_fields=["assigned_to"])
        post_message(self.ticket, self.requester, "Answered my own.", kind="reply")
        self.assertEqual(OutboundEmail.objects.count(), 0)

    def test_no_recipient_no_email(self):
        ghost = User.objects.create_user("ghost", "", "pw")
        ticket = Ticket.objects.create(
            title="No email anywhere", description="?", created_by=ghost, requester_email=""
        )
        post_message(ticket, self.agent, "Hello?", kind="reply")
        self.assertEqual(OutboundEmail.objects.count(), 0)

    def test_loop_guard_skips_inbox_address(self):
        from apps.notifications.email import send_event_email

        self.assertFalse(send_event_email("resolved", self.ticket, "support@acme.com", {}))
        self.assertEqual(OutboundEmail.objects.count(), 0)
        # A ticket whose requester is the inbox address itself sends nothing.
        looped = Ticket.objects.create(
            title="Loop ticket",
            description="?",
            created_by=self.requester,
            requester_email="support@acme.com",
        )
        post_message(looped, self.agent, "Reply into the loop.", kind="reply")
        self.assertEqual(OutboundEmail.objects.count(), 0)

    def test_loop_guard_is_case_insensitive(self):
        from apps.notifications.email import send_event_email

        self.assertFalse(send_event_email("resolved", self.ticket, "Support@ACME.com", {}))
        self.assertEqual(OutboundEmail.objects.count(), 0)

    def test_reply_on_behalf_ticket_emails_requester(self):
        # An agent opens a ticket for a colleague and answers it: the
        # colleague — not the agent — is the requester and must be told.
        behalf = Ticket.objects.create(
            title="VPN for a colleague",
            description="...",
            created_by=self.agent,
            assigned_to=self.agent,
            requester_email="colleague@example.com",
        )
        post_message(behalf, self.agent, "Access granted.", kind="reply")
        rows = OutboundEmail.objects.filter(to_addr="colleague@example.com")
        self.assertEqual(rows.count(), 1)
        self.assertIn(behalf.display_key, rows.get().subject)

    def test_reply_does_not_email_actor_own_address(self):
        # The requester address happens to be the replying agent's own.
        ticket = Ticket.objects.create(
            title="Agent's own request",
            description="...",
            created_by=self.requester,
            requester_email="agent1@example.com",
        )
        post_message(ticket, self.agent, "Sorted directly.", kind="reply")
        self.assertEqual(OutboundEmail.objects.count(), 0)

    def test_status_change_does_not_email_actor_own_address(self):
        # The requester address happens to be the acting admin's own.
        admin = User.objects.create_user("rooty", "rooty@example.com", "pw", role="admin")
        ticket = Ticket.objects.create(
            title="Admin's own request",
            description="...",
            created_by=self.requester,
            requester_email="rooty@example.com",
        )
        ticket.status = "resolved"
        ticket.save(update_fields=["status"])
        ticket_status_changed.send(sender=Ticket, ticket=ticket, actor=admin, new_status="resolved")
        self.assertEqual(OutboundEmail.objects.count(), 0)

    @override_settings(NOTIFY_STATUS_EMAILS=False)
    def test_setting_off_still_emails_replies(self):
        post_message(self.ticket, self.agent, "Replies always email.", kind="reply")
        self.assertEqual(OutboundEmail.objects.filter(to_addr="cust@example.com").count(), 1)

    def test_notice_carries_body_and_threading_header(self):
        from apps.notifications.email import send_event_email

        self.assertTrue(send_event_email("resolved", self.ticket, "other@example.com", {}))
        row = OutboundEmail.objects.get(to_addr="other@example.com")
        self.assertEqual(row.status, "queued")
        self.assertIsNone(row.message)
        self.assertTrue(row.subject.startswith(f"[{self.ticket.display_key}]"))
        self.assertNotIn("\n", row.subject)
        self.assertIn("marked as resolved", row.body)
        self.assertEqual(row.headers["Reply-To"], self.inbox.reply_to_address(self.ticket))
        self.assertEqual(row.headers["Auto-Submitted"], "auto-generated")

    def test_agent_reply_sends_the_reply_itself_once(self):
        self.client.force_login(self.agent)
        self.client.post(
            reverse("tickets:ticket_detail", args=[self.ticket.pk]),
            {"action": "message", "body": "Unplug it.", "message_kind": "reply"},
        )
        row = OutboundEmail.objects.get()
        self.assertEqual(row.to_addr, "cust@example.com")
        self.assertIn("Unplug it.", row.body)
        self.assertEqual(row.message.body, "Unplug it.")

    def test_customer_is_not_sent_their_own_web_reply(self):
        post_message(self.ticket, self.requester, "Still broken.", kind="reply")
        self.assertFalse(OutboundEmail.objects.filter(to_addr="cust@example.com").exists())

    def test_customer_reply_by_email_reaches_every_assignee_once(self):
        second = User.objects.create_user("agent2", "agent2@example.com", "pw", role="agent")
        self.ticket.assigned_users.set([self.agent, second])
        to = self.inbox.reply_to_address(self.ticket)
        result = ingest_email(_raw(sender="cust@example.com", to=to, mid="<r1@ex>"), self.inbox)
        self.assertEqual(result["status"], "appended")
        self.assertEqual(
            sorted(OutboundEmail.objects.values_list("to_addr", flat=True)),
            ["agent1@example.com", "agent2@example.com"],
        )

    def test_a_new_ticket_by_email_is_not_announced_as_a_reply(self):
        ingest_email(_raw(sender="new@example.com", mid="<n1@ex>"), self.inbox)
        self.assertEqual(OutboundEmail.objects.count(), 0)

    def test_an_automatic_answer_does_not_email_the_assignee(self):
        raw = _raw(
            sender="cust@example.com", to=self.inbox.reply_to_address(self.ticket), mid="<a1@ex>"
        )
        ingest_email(b"Auto-Submitted: auto-replied\r\n" + raw, self.inbox)
        self.assertEqual(OutboundEmail.objects.count(), 0)

    def test_loop_guard_covers_every_inbox_and_plus_addresses(self):
        from apps.notifications.email import send_event_email

        Inbox.objects.create(name="Billing", email_address="billing@acme.com", active=True)
        for address in ("billing@acme.com", "Billing+t-abc@acme.com", "support+t-abc@acme.com"):
            self.assertFalse(send_event_email("resolved", self.ticket, address, {}), address)
            self.ticket.requester_email = address
            self.ticket.save(update_fields=["requester_email"])
            post_message(self.ticket, self.agent, "Into the loop.", kind="reply")
        self.assertEqual(OutboundEmail.objects.count(), 0)

    def test_notice_leaves_from_the_ticket_inbox(self):
        billing = Inbox.objects.create(name="Billing", email_address="b@acme.com", active=True)
        self.ticket.inbox = billing
        self.ticket.save(update_fields=["inbox"])
        self._set_status("resolved", self.agent)
        self.assertEqual(OutboundEmail.objects.get().inbox, billing)

    def test_plain_text_mail_is_not_html_escaped(self):
        self.ticket.title = "Tom & Jerry's <VPN>"
        self.ticket.save(update_fields=["title"])
        self._set_status("resolved", self.agent)
        self.assertIn("Tom & Jerry's <VPN>", OutboundEmail.objects.get().body)
        post_message(self.ticket, self.requester, "Hm", kind="reply")
        row = OutboundEmail.objects.get(to_addr="agent1@example.com")
        self.assertIn("Tom & Jerry's <VPN>", row.subject)

    def _mail_in(self, sender, body="Between us: he broke it."):
        to = self.inbox.reply_to_address(self.ticket)
        return ingest_email(_raw(sender=sender, to=to, body=body, mid="<s1@ex>"), self.inbox)

    def test_an_agents_answer_by_email_is_an_internal_note(self):
        self._set_status("resolved", self.requester)
        message = self._mail_in("agent1@example.com")["message"]
        self.assertFalse(message.is_public)
        self.assertEqual(message.kind, "note")
        # From is easily forged, so the note never speaks as the agent.
        self.assertIsNone(message.author)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "resolved")
        self.assertEqual(OutboundEmail.objects.count(), 0)
        self.client.force_login(self.requester)
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertNotContains(page, "Between us")

    def test_staff_who_are_the_requester_still_answer_in_public(self):
        self.ticket.requester_email = "agent1@example.com"
        self.ticket.save(update_fields=["requester_email"])
        message = self._mail_in("agent1@example.com", "It works now.")["message"]
        self.assertTrue(message.is_public)
        self.assertEqual(message.kind, "incoming_email")

    def test_an_emailed_note_is_marked_as_unverified(self):
        self._mail_in("agent1@example.com")
        self.client.force_login(self.agent)
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertContains(page, "Between us")
        self.assertContains(page, "sender not verified")
        self.assertContains(page, "agent1@example.com")

    def test_answering_an_emailed_note_does_not_join_the_ticket(self):
        self._mail_in("agent1@example.com")
        raw = _raw(sender="stranger@example.com", mid="<x1@ex>", in_reply_to="<s1@ex>")
        self.assertIsNone(find_ticket(parse_email(raw)))

    def test_staff_see_that_a_reply_was_not_delivered(self):
        message = post_message(self.ticket, self.agent, "We are on it.", kind="reply")
        message.refresh_from_db()
        message.email_status = "failed"
        message.save(update_fields=["email_status"])
        url = reverse("tickets:ticket_detail", args=[self.ticket.pk])
        self.client.force_login(self.agent)
        self.assertContains(self.client.get(url), "Delivery failed")
        self.client.force_login(self.requester)
        self.assertNotContains(self.client.get(url), "Delivery failed")

    def test_mail_without_a_sender_is_not_taken_in(self):
        User.objects.create_user("noaddress", "", "pw", role="admin")
        raw = _raw(to=self.inbox.reply_to_address(self.ticket), mid="<e1@ex>")
        for sender in (b"", b"From: \r\n", b"From: Someone\r\n"):
            headers = raw.replace(b"From: a@ex.com\n", sender)
            self.assertNotIn(b"a@ex.com", headers)
            result = ingest_email(headers, self.inbox)
            self.assertEqual(result["status"], "no_sender", sender)
        self.assertEqual(self.ticket.messages.count(), 0)
        self.assertEqual(Ticket.objects.count(), 1)

    def test_an_emailed_message_carries_no_staff_badge(self):
        ingest_email(_raw(sender="agent1@example.com", mid="<b1@ex>"), self.inbox)
        ticket = Ticket.objects.latest("pk")
        self.client.force_login(self.agent)
        page = self.client.get(reverse("tickets:ticket_detail", args=[ticket.pk]))
        self.assertContains(page, "Email in")
        self.assertNotContains(page, 'msg-role-agent">')
