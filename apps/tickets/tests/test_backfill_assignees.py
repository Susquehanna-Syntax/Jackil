"""Backfilling the lead assignment into ``assigned_users`` (migration 0011).

The migration's before-state is a ticket whose only assignment is the
``assigned_to`` lead — no row in the M2M's through table. ``ticket_assign`` used
to write exactly that; it now fills both fields, so the tests build the shape
with the same bare field writes and exercise ``copy_leads`` directly.
"""

import importlib.util
from pathlib import Path

from django.apps import apps as global_apps
from django.test import TestCase

from apps.accounts.models import User
from apps.tickets.models import Ticket

_MIGRATION = (
    Path(__file__).resolve().parent.parent
    / "migrations"
    / "0013_backfill_assigned_users_from_lead.py"
)
_spec = importlib.util.spec_from_file_location("backfill_assigned_users_0011", _MIGRATION)
backfill = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(backfill)


class BackfillLeadTests(TestCase):
    def setUp(self):
        self.creator = User.objects.create_user("creator", "c@x.com", "pw", role="customer")
        self.agent = User.objects.create_user("aria", "a@x.com", "pw", role="agent")
        self.colleague = User.objects.create_user("cole", "b@x.com", "pw", role="agent")
        self.through = Ticket.assigned_users.through

    def _ticket(self, title, chip=None, lead=None):
        """A ticket built field-by-field: an ``assigned_users`` row, a lead, or both."""
        ticket = Ticket.objects.create(title=title, description="", created_by=self.creator)
        if chip:
            self.through.objects.create(ticket_id=ticket.pk, user_id=chip.pk)
        if lead:
            Ticket.objects.filter(pk=ticket.pk).update(assigned_to=lead)
            ticket.refresh_from_db()
        return ticket

    def test_a_lead_only_ticket_gains_its_lead_as_an_assignee(self):
        ticket = self._ticket("Lead only", lead=self.agent)
        backfill.copy_leads(global_apps, None)
        self.assertEqual(list(ticket.assigned_users.all()), [self.agent])

    def test_existing_collaborators_are_kept_and_not_replaced(self):
        ticket = self._ticket("Lead plus colleague", chip=self.colleague, lead=self.agent)
        backfill.copy_leads(global_apps, None)
        self.assertCountEqual(ticket.assigned_users.all(), [self.agent, self.colleague])

    def test_a_lead_already_in_the_assignees_is_not_duplicated(self):
        ticket = self._ticket("Lead already there", chip=self.agent, lead=self.agent)
        backfill.copy_leads(global_apps, None)
        self.assertEqual(self.through.objects.filter(ticket=ticket).count(), 1)

    def test_unassigned_tickets_are_left_alone(self):
        ticket = self._ticket("Nobody yet")
        backfill.copy_leads(global_apps, None)
        self.assertEqual(list(ticket.assigned_users.all()), [])

    def test_running_the_backfill_twice_adds_nothing(self):
        ticket = self._ticket("Lead only twice", lead=self.agent)
        backfill.copy_leads(global_apps, None)
        backfill.copy_leads(global_apps, None)
        self.assertEqual(self.through.objects.filter(ticket=ticket).count(), 1)
