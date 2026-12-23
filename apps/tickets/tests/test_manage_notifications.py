"""Tests for the Manage Ticket panel (action=manage), which replaces the old
Assign page: it records a system event on every field it changes and notifies
the people affected by it."""

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.notifications.models import Notification
from apps.tickets.models import Ticket, TicketMessage


class ManagePanelNotificationTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user(
            username="agent", email="agent@x.com", password="p", role="agent"
        )
        self.teammate = User.objects.create_user(
            username="teammate", email="team@x.com", password="p", role="agent"
        )
        self.requester = User.objects.create_user(
            username="requester", email="req@x.com", password="p", role="customer"
        )
        self.client = Client(SERVER_NAME="localhost")
        self.client.force_login(self.agent)

    def _ticket(self, **kwargs):
        defaults = {
            "title": "Printer on fire",
            "description": "D",
            "created_by_id": self.requester.pk,
        }
        defaults.update(kwargs)
        return Ticket.objects.create(**defaults)

    def _manage(self, ticket, **post):
        """The manage form's exact payload: the panel always posts assignees,
        priority, status and due date."""
        data = {
            "action": "manage",
            "assigned_users": ",".join(str(pk) for pk in post.pop("assign", [])),
            "priority": post.pop("priority", ticket.priority),
            "status": post.pop("status", ticket.status),
            "due_at": "",
        }
        data.update(post)
        return self.client.post(reverse("tickets:ticket_detail", args=[ticket.pk]), data)

    def test_added_assignees_are_notified(self):
        ticket = self._ticket()
        self._manage(ticket, assign=[self.teammate.pk])
        note = Notification.objects.filter(recipient=self.teammate).first()
        self.assertIsNotNone(note)
        self.assertEqual(note.verb, "You were assigned to “Printer on fire”")
        self.assertEqual(note.ticket, ticket)
        self.assertEqual(note.actor, self.agent)

    def test_only_newly_added_assignees_are_notified(self):
        ticket = self._ticket()
        ticket.assigned_users.add(self.teammate)
        self._manage(ticket, assign=[self.teammate.pk, self.agent.pk])
        self.assertFalse(Notification.objects.filter(recipient=self.teammate).exists())
        self.assertEqual(set(ticket.assigned_users.all()), {self.teammate, self.agent})

    def test_unassigning_clears_the_list_without_notifying(self):
        ticket = self._ticket()
        ticket.assigned_users.add(self.teammate)
        self._manage(ticket)
        self.assertEqual(list(ticket.assigned_users.all()), [])
        self.assertFalse(Notification.objects.exists())

    def test_resolving_notifies_the_requester(self):
        ticket = self._ticket()
        self._manage(ticket, resolve="1")
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "resolved")
        note = Notification.objects.filter(recipient=self.requester).first()
        self.assertIsNotNone(note)
        self.assertEqual(note.verb, 'Your ticket was resolved: "Printer on fire"')

    def test_closing_notifies_the_requester(self):
        ticket = self._ticket()
        self._manage(ticket, close="1")
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "closed")
        self.assertIsNotNone(ticket.closed_at)
        note = Notification.objects.filter(recipient=self.requester).first()
        self.assertIsNotNone(note)
        self.assertEqual(note.verb, 'Your ticket was closed: "Printer on fire"')

    def test_reopening_then_resolving_notifies_once_each_cycle(self):
        ticket = self._ticket(status="resolved", closed_at=timezone.now())
        Notification.objects.create(recipient=self.requester, verb="earlier", ticket=ticket)
        self._manage(ticket, status="open")
        self.assertEqual(Notification.objects.filter(recipient=self.requester).count(), 1)
        self._manage(ticket, resolve="1")
        self.assertEqual(
            [n.verb for n in Notification.objects.filter(recipient=self.requester).order_by("pk")],
            ["earlier", 'Your ticket was resolved: "Printer on fire"'],
        )

    def test_agent_resolving_their_own_ticket_does_not_self_notify(self):
        ticket = self._ticket(created_by_id=self.agent.pk)
        self._manage(ticket, resolve="1")
        self.assertFalse(Notification.objects.exists())

    def test_resolving_a_ticket_whose_requester_is_gone(self):
        ticket = self._ticket()
        self.requester.delete()
        ticket.refresh_from_db()
        self._manage(ticket, resolve="1")
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "resolved")
        self.assertFalse(Notification.objects.exists())

    def test_priority_change_alone_leaves_status_and_notifications_alone(self):
        ticket = self._ticket(status="in_progress")
        Notification.objects.create(
            recipient=self.requester, verb="New reply on “Printer on fire”", ticket=ticket
        )
        self._manage(ticket, priority="high")
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "in_progress")
        self.assertIsNone(ticket.closed_at)
        self.assertEqual(ticket.priority, "high")
        self.assertEqual(
            [n.verb for n in Notification.objects.filter(recipient=self.requester)],
            ["New reply on “Printer on fire”"],
        )

    def test_reopening_clears_closed_at_and_notifies_nobody(self):
        ticket = self._ticket(status="closed", closed_at=timezone.now())
        self._manage(ticket, status="open")
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "open")
        self.assertIsNone(ticket.closed_at)
        self.assertFalse(Notification.objects.exists())

    def test_resolution_records_one_system_event(self):
        ticket = self._ticket()
        self._manage(ticket, resolve="1")
        events = TicketMessage.objects.filter(ticket=ticket, kind="system")
        self.assertEqual([e.body for e in events], ["Status changed from Open to Resolved"])
        self.assertFalse(events.first().is_public)

    def test_manage_form_starts_with_current_assignees(self):
        """An empty assignee field clears every assignee, so the form must
        start out holding the current ones; otherwise saving a priority change
        would unassign everybody."""
        ticket = self._ticket()
        ticket.assigned_users.set([self.agent, self.teammate])
        page = self.client.get(reverse("tickets:ticket_detail", args=[ticket.pk]))
        html = page.content.decode()
        self.assertIn('<select name="assigned_users" multiple', html)
        for person in (self.agent, self.teammate):
            self.assertIn(f'<option value="{person.pk}" selected', html)

    def test_the_form_sends_one_field_for_each_person_and_can_clear_them(self):
        ticket = self._ticket()
        url = reverse("tickets:ticket_detail", args=[ticket.pk])
        both = ["", self.agent.pk, self.teammate.pk]
        self.client.post(url, {"action": "manage", "assigned_users": both})
        self.assertCountEqual(ticket.assigned_users.all(), [self.agent, self.teammate])
        self.client.post(url, {"action": "manage", "assigned_users": [""]})
        self.assertFalse(ticket.assigned_users.exists())
