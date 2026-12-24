"""Assigning a ticket must land in the field the UI renders (assigned_users).

The header, the ticket list and the customer list all read ``assigned_users``;
``ticket_assign`` used to set only ``assigned_to``, so the conversation logged
"Assigned to X." while the header still said "Unassigned".
"""

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.tickets.filters import filter_tickets
from apps.tickets.models import Ticket


def make_user(username, role):
    return User.objects.create_user(username, f"{username}@x.com", "pw", role=role)


class AssignViewWritesTheRenderedFieldTests(TestCase):
    """The issue's repro: assign, then the header must not say "Unassigned"."""

    def setUp(self):
        self.agent = make_user("aria", "agent")
        self.admin = make_user("ad", "admin")
        self.customer = make_user("boa", "customer")
        self.ticket = Ticket.objects.create(
            title="VPN access", description="", created_by=self.customer
        )

    def _assign(self, user_id):
        self.client.force_login(self.admin)
        return self.client.post(
            reverse("tickets:ticket_assign", args=[self.ticket.pk]), {"user_id": user_id}
        )

    def test_assign_populates_assigned_users_so_the_header_shows_the_agent(self):
        self._assign(self.agent.pk)
        self.ticket.refresh_from_db()
        self.assertEqual(list(self.ticket.assigned_users.all()), [self.agent])
        self.assertEqual(self.ticket.assigned_to, self.agent)

        body = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk])).content
        self.assertIn(b"aria", body)
        self.assertNotIn(b"Unassigned", body)

    def test_assigning_a_ticket_replaces_the_previous_assignees(self):
        colleague = make_user("cole", "agent")
        self.ticket.assigned_users.set([colleague])

        self._assign(self.agent.pk)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.assigned_to, self.agent)
        self.assertEqual(list(self.ticket.assigned_users.all()), [self.agent])

    def test_unassign_clears_both_assignment_fields(self):
        self._assign(self.agent.pk)
        self._assign("")
        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.assigned_to)
        self.assertEqual(list(self.ticket.assigned_users.all()), [])

    def test_the_new_assignee_appears_in_the_ticket_list_row(self):
        type(self.agent).objects.filter(pk=self.agent.pk).update(department="Night shift")
        self._assign(self.agent.pk)
        body = self.client.get(reverse("tickets:ticket_list"), {"partial": 1}).content.decode()
        self.assertIn("VPN access", body)
        self.assertIn("Night shift", body)
        self.assertNotIn("Unassigned", body)

    def test_mine_and_unassigned_filters_follow_the_assignment(self):
        unassigned = Ticket.objects.create(
            title="Printer jam", description="", created_by=self.customer
        )
        collaborator_only = Ticket.objects.create(
            title="VPN for the branch", description="", created_by=self.customer
        )
        collaborator_only.assigned_users.set([self.agent])
        self._assign(self.agent.pk)

        mine = filter_tickets(Ticket.objects.all(), {"assigned": "mine"}, self.agent)
        self.assertCountEqual(mine, [self.ticket, collaborator_only])

        remaining = filter_tickets(Ticket.objects.all(), {"assigned": "unassigned"}, self.agent)
        self.assertCountEqual(remaining, [unassigned])
