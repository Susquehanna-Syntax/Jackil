"""Idempotence for the demo seed's links and for what ``--fresh`` clears."""

from io import StringIO

from django.core.management import call_command
from django.test import TestCase, override_settings

from apps.accounts.models import User
from apps.items.models import Item, ItemKind
from apps.links.models import DynamicLink
from apps.projects.models import Project, Sprint
from apps.tickets.models import Ticket


def ticket_end_links():
    """Links still addressed by a ticket that no longer exists."""
    live = {str(pk) for pk in Ticket.objects.values_list("pk", flat=True)}
    return [
        link
        for link in DynamicLink.objects.all()
        if (link.source_type == "ticket" and link.source_id not in live)
        or (link.target_type == "ticket" and link.target_id not in live)
    ]


@override_settings(DEBUG=True)  # the demo data refuses a server
class FreshSeedTests(TestCase):
    def setUp(self):
        call_command("seed_demo", stdout=StringIO())

    def test_fresh_rebuilds_the_demo_projects_instead_of_keeping_them(self):
        self.assertTrue(Project.objects.filter(key="OPS").exists())
        sprints = Sprint.objects.count()
        self.assertGreater(sprints, 0)

        call_command("seed_demo", "--fresh", stdout=StringIO())

        for key in ("OPS", "WEB"):
            self.assertEqual(Project.objects.filter(key=key).count(), 1, key)
        # One set of boards, not one per run: the old sprints went with the old
        # projects rather than being kept alongside a second copy.
        self.assertEqual(Sprint.objects.count(), sprints)

    def test_fresh_leaves_no_ticket_links_behind(self):
        self.assertGreater(Ticket.objects.count(), 0)
        call_command("seed_demo", "--fresh", stdout=StringIO())
        self.assertEqual(ticket_end_links(), [])

    def test_fresh_reseeds_the_links_it_deleted(self):
        """--fresh clears the tickets the links pointed at, so they come back."""
        call_command("seed_demo", "--fresh", stdout=StringIO())
        affected = DynamicLink.objects.filter(
            source_type="ticket", target_type="item", relation="affects"
        )
        self.assertTrue(affected.exists())
        self.assertTrue(DynamicLink.objects.filter(relation="documented_in").exists())

    def test_a_stranded_row_does_not_stand_in_for_the_demo_link(self):
        """A row no delete announced must be swept before the seed looks for its
        own links, not matched as one."""
        admin = User.objects.create_user("linker", "l@example.com", "pw", role="admin")
        kind = ItemKind.objects.get(name="Server")
        mail_item = Item.objects.create(name="Old mail server", kind=kind)
        ticket = Ticket.objects.create(title="Ancient outage", description="b", created_by=admin)
        DynamicLink.objects.create(
            source_type="ticket",
            source_id=str(ticket.pk),
            target_type="item",
            target_id=str(mail_item.pk),
            relation="affects",
        )
        # What no signal announces: the row outlives its ticket by an id nobody
        # can answer for.
        DynamicLink.objects.update(source_id="999999")
        Ticket.objects.filter(pk=ticket.pk).delete()

        call_command("seed_demo", "--fresh", stdout=StringIO())

        affected = DynamicLink.objects.filter(source_type="ticket", relation="affects")
        self.assertEqual(affected.count(), 1, "one live link per pair the demo wants")
        live = {str(pk) for pk in Ticket.objects.values_list("pk", flat=True)}
        self.assertIn(affected.first().source_id, live)


@override_settings(DEBUG=True)  # the demo data refuses a server
class SecondRunTests(TestCase):
    def test_second_run_does_not_stack_ticket_links(self):
        call_command("seed_demo", stdout=StringIO())
        before = DynamicLink.objects.filter(relation="affects").count()
        self.assertGreater(before, 0)
        call_command("seed_demo", stdout=StringIO())
        self.assertEqual(DynamicLink.objects.filter(relation="affects").count(), before)
