import importlib

from django.apps import apps as global_apps
from django.db import IntegrityError, transaction
from django.test import TestCase

from apps.accounts.models import User
from apps.tickets.models import Ticket, TicketKeyCounter


def _make_ticket(user, title="T"):
    return Ticket.objects.create(title=title, description="D", created_by=user)


class TicketKeyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("keyuser", "key@ex.com", "x")

    def test_new_ticket_gets_sequential_key(self):
        first = _make_ticket(self.user, "one")
        second = _make_ticket(self.user, "two")
        self.assertRegex(first.key, r"^TKT-\d+$")
        first_number = int(first.key.split("-")[1])
        second_number = int(second.key.split("-")[1])
        self.assertEqual(second_number, first_number + 1)

    def test_display_key_falls_back_to_pk(self):
        ticket = _make_ticket(self.user)
        self.assertEqual(ticket.display_key, ticket.key)
        ticket.key = ""
        self.assertEqual(ticket.display_key, f"#{ticket.pk}")

    def test_key_is_unique(self):
        first = _make_ticket(self.user, "one")
        dup = Ticket(title="dup", description="D", created_by=self.user, key=first.key)
        with self.assertRaises(IntegrityError), transaction.atomic():
            dup.save()


class TicketKeyBackfillTests(TestCase):
    def test_backfill_gives_existing_tickets_keys(self):
        migration = importlib.import_module("apps.tickets.migrations.0014_ticket_key")
        user = User.objects.create_user("old", "old@ex.com", "x")
        one = _make_ticket(user, "one")
        two = _make_ticket(user, "two")

        migration.backfill_ticket_keys(global_apps, None)

        one.refresh_from_db()
        two.refresh_from_db()
        self.assertEqual(one.key, f"TKT-{one.pk}")
        self.assertEqual(two.key, f"TKT-{two.pk}")
        counter = TicketKeyCounter.objects.get(prefix="TKT")
        self.assertEqual(counter.next_number, max(one.pk, two.pk) + 1)

        # A ticket created after the backfill continues past the backfilled range.
        three = _make_ticket(user, "three")
        self.assertEqual(three.key, f"TKT-{max(one.pk, two.pk) + 1}")
