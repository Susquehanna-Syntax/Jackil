"""Pruning: dropping links whose ends no longer exist, Vigil's included."""

from io import StringIO
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from apps.items.models import Item, ItemKind
from apps.links.models import DynamicLink
from apps.links.pruning import prune_links, removed_summary
from apps.tickets.models import Ticket
from apps.vigil import links as vigil_links
from apps.vigil.test_links import HOST_ITEM, FakeClient, make_user


class PruneTests(TestCase):
    def setUp(self):
        cache.clear()
        self.admin = make_user("coral", "admin")
        kind = ItemKind.objects.get(name="Server")
        self.item = Item.objects.create(name="Mail server", kind=kind)

    def stored(self, source, target):
        """A link from raw ends, bypassing the checks ``add_link`` makes."""
        return DynamicLink.objects.create(
            source_type=source[0], source_id=source[1], target_type=target[0], target_id=target[1]
        )

    def test_an_end_no_object_answers_for_is_pruned(self):
        dead_ticket = self.stored(("item", str(self.item.pk)), ("ticket", "4242"))
        gone_page = self.stored(("page", "77"), ("item", str(self.item.pk)))

        self.assertEqual(prune_links(), {"page": 1, "ticket": 1})
        self.assertFalse(DynamicLink.objects.filter(pk=dead_ticket.pk).exists())
        self.assertFalse(DynamicLink.objects.filter(pk=gone_page.pk).exists())

    def test_everything_survives_when_both_ends_answer(self):
        ticket = Ticket.objects.create(title="Mail", description="b", created_by=self.admin)
        kept = self.stored(("item", str(self.item.pk)), ("ticket", str(ticket.pk)))

        self.assertEqual(prune_links(), {})
        self.assertTrue(DynamicLink.objects.filter(pk=kept.pk).exists())

    def test_a_host_vigil_no_longer_names_is_pruned(self):
        live = self.stored(("item", str(self.item.pk)), ("vigil:host", "42"))
        gone = self.stored(("item", str(self.item.pk)), ("vigil:host", "99"))
        fake = FakeClient(items={"42": HOST_ITEM})

        with patch.object(vigil_links, "get_client", return_value=fake):
            removed = prune_links()

        self.assertEqual(removed, {"vigil:host": 1})
        self.assertTrue(DynamicLink.objects.filter(pk=live.pk).exists())
        self.assertFalse(DynamicLink.objects.filter(pk=gone.pk).exists())

    def test_vigil_answering_nothing_is_no_reason_to_prune(self):
        kept = self.stored(("item", str(self.item.pk)), ("vigil:host", "42"))

        with patch.object(vigil_links, "get_client", return_value=None):
            self.assertEqual(prune_links(), {})
        self.assertTrue(DynamicLink.objects.filter(pk=kept.pk).exists())

    def test_a_link_between_two_dead_ends_goes_once(self):
        gone = self.stored(("ticket", "4242"), ("item", "9999"))

        self.assertEqual(sum(prune_links().values()), 1)
        self.assertFalse(DynamicLink.objects.filter(pk=gone.pk).exists())


class PruneCommandTests(TestCase):
    def test_command_reports_and_clears(self):
        make_user("coral", "admin")
        DynamicLink.objects.create(
            source_type="ticket", source_id="4242", target_type="page", target_id="77"
        )
        out = StringIO()
        call_command("prune_links", stdout=out)

        self.assertIn("Removed 1 link (ticket 1)", out.getvalue())
        self.assertEqual(DynamicLink.objects.count(), 0)

    def test_command_says_so_when_there_is_nothing_to_do(self):
        out = StringIO()
        call_command("prune_links", stdout=out)
        self.assertIn("No links to remove", out.getvalue())


class SummaryTests(SimpleTestCase):
    def test_summary_names_the_ends_that_went(self):
        self.assertEqual(removed_summary({"ticket": 2, "vigil:host": 1}), "ticket 2, vigil:host 1")
