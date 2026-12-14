from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.sla.service import escalate
from apps.tickets.models import Ticket
from apps.tickets.services import post_message, record_system_event


class PostMessageTest(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.agent)

    def test_reply_is_public_note_is_private(self):
        reply = post_message(self.ticket, self.agent, "hi", kind="reply")
        note = post_message(self.ticket, self.agent, "secret", kind="note")
        self.assertTrue(reply.is_public)
        self.assertFalse(note.is_public)

    def test_explicit_is_public_overrides_default(self):
        msg = post_message(self.ticket, self.agent, "x", kind="note", is_public=True)
        self.assertTrue(msg.is_public)

    def test_system_event_is_internal(self):
        ev = record_system_event(self.ticket, self.agent, "Status changed.")
        self.assertEqual(ev.kind, "system")
        self.assertFalse(ev.is_public)


class SystemEventPunctuationTests(TestCase):
    """Issue #31: system events are short phrases with no trailing period."""

    def setUp(self):
        self.admin = User.objects.create_user(username="admin", password="pass", role="admin")
        self.agent = User.objects.create_user(
            username="agent", password="pass", role="agent", first_name="Ada"
        )
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.admin)

    def test_record_system_event_strips_trailing_period(self):
        ev = record_system_event(self.ticket, self.agent, "Status changed from Open to Closed.")
        self.assertEqual(ev.body, "Status changed from Open to Closed")

    def test_an_ellipsis_survives(self):
        ev = record_system_event(self.ticket, None, "Automation note: waiting on the vendor...")
        self.assertEqual(ev.body, "Automation note: waiting on the vendor...")

    def test_assign_event_has_no_trailing_period(self):
        self.client.force_login(self.admin)
        r = self.client.post(
            reverse("tickets:ticket_assign", args=[self.ticket.pk]),
            {"user_id": self.agent.pk},
        )
        self.assertEqual(r.status_code, 302)
        ev = self.ticket.messages.filter(kind="system").latest("created_at")
        self.assertEqual(ev.body, "Assigned to Ada")
        self.assertFalse(ev.body.endswith("."))

    def test_sla_breach_event_has_no_trailing_period(self):
        escalate(self.ticket, ["response"])
        ev = self.ticket.messages.filter(kind="system").latest("created_at")
        self.assertEqual(ev.body, "SLA response target breached")
        self.assertFalse(ev.body.endswith("."))
