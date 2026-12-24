"""Links left behind by a delete, and what prunes them."""

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.items.models import Item, ItemKind
from apps.items.views import _open_ticket_item_ids
from apps.links.models import DynamicLink
from apps.links.pruning import prune_links
from apps.links.registry import _TYPES, LinkTarget, Resolver, register_type
from apps.links.service import add_link
from apps.projects import service
from apps.tenancy.models import Organization
from apps.tickets.models import Ticket
from apps.wiki.models import Page, Space
from apps.wiki.service import needs_attention


def make_user(username, role):
    return User.objects.create_user(username, f"{username}@x.com", "pw", role=role)


class NeedsAttentionTests(TestCase):
    def setUp(self):
        self.agent = make_user("aria", "agent")
        self.space = Space.objects.create(name="Servers")
        self.page = Page.objects.create(space=self.space, title="Mail runbook", author=self.agent)

    def attention_reasons(self):
        return {p.pk: reason for p, reason in needs_attention(Organization.default(), limit=50)}

    def test_a_deleted_ticket_stops_counting_as_open_work_on_a_page(self):
        open_ticket = Ticket.objects.create(
            title="Mail is down", description="body", created_by=self.agent
        )
        add_link(
            self.agent,
            ("ticket", str(open_ticket.pk)),
            ("page", str(self.page.pk)),
            "documented_in",
        )
        self.assertIn("open ticket", self.attention_reasons()[self.page.pk])

        open_ticket.delete()

        self.assertNotIn(
            "open ticket",
            self.attention_reasons().get(self.page.pk, ""),
            "a page can't be waiting on a ticket that no longer exists",
        )


class OpenTicketItemsTests(TestCase):
    def setUp(self):
        self.agent = make_user("aria", "agent")
        self.kind = ItemKind.objects.get(name="Server")
        self.item = Item.objects.create(name="Mail server", kind=self.kind)

    def test_a_deleted_ticket_no_longer_counts_as_an_open_ticket_on_an_item(self):
        ticket = Ticket.objects.create(
            title="Mail is down", description="body", created_by=self.agent
        )
        add_link(self.agent, ("item", str(self.item.pk)), ("ticket", str(ticket.pk)), "affects")
        self.assertEqual(_open_ticket_item_ids(Item.objects.all()), {str(self.item.pk)})

        ticket.delete()

        self.assertEqual(_open_ticket_item_ids(Item.objects.all()), set())


class DeletedEndTests(TestCase):
    def setUp(self):
        self.agent = make_user("aria", "agent")
        self.space = Space.objects.create(name="Servers")
        self.ticket = Ticket.objects.create(
            title="Mail is down", description="body", created_by=self.agent
        )

    def test_a_page_taken_with_its_space_takes_its_links(self):
        page = Page.objects.create(space=self.space, title="Mail runbook", author=self.agent)
        add_link(
            self.agent,
            ("ticket", str(self.ticket.pk)),
            ("page", str(page.pk)),
            "documented_in",
        )

        Space.objects.filter(pk=self.space.pk).delete()

        self.assertEqual(
            [str(link) for link in DynamicLink.objects.all()],
            [],
            "the page's end went with the space, and its link should have too",
        )
        # The ticket keeps its own end: only the page's links went.
        self.assertTrue(Ticket.objects.filter(pk=self.ticket.pk).exists())


class CascadeThroughTheOrmTests(TestCase):
    def test_an_issue_taken_with_its_board_takes_its_links(self):
        admin = make_user("coral", "admin")
        project = service.create_project(admin, "NET", "Networking", "scrum")
        issue = service.create_issue(admin, project, title="Patch the switch")
        item = Item.objects.create(name="Core switch", kind=ItemKind.objects.get(name="Server"))
        add_link(
            admin,
            ("card", str(issue.pk)),
            ("item", str(item.pk)),
            "relates_to",
        )

        project.delete()

        self.assertEqual(DynamicLink.objects.count(), 0)


class PruneTests(TestCase):
    """What the receivers can't reach: a delete that sent no signal."""

    def setUp(self):
        make_user("coral", "admin")
        self.agent = make_user("aria", "agent")
        self.space = Space.objects.create(name="Servers")
        self.page = Page.objects.create(space=self.space, title="Mail runbook", author=self.agent)
        self.ticket = Ticket.objects.create(
            title="Mail is down", description="body", created_by=self.agent
        )

    def test_sweeping_drops_a_link_whose_end_nothing_answers_for(self):
        dead = DynamicLink.objects.create(
            source_type="ticket",
            source_id=str(self.ticket.pk),
            target_type="page",
            target_id=str(self.page.pk + 500),
        )

        self.assertEqual(prune_links(), {"page": 1})
        self.assertFalse(DynamicLink.objects.filter(pk=dead.pk).exists())


class PanelRemovalTests(TestCase):
    def setUp(self):
        make_user("coral", "admin")
        self.agent = make_user("aria", "agent")
        self.kind = ItemKind.objects.get(name="Server")
        self.item = Item.objects.create(name="Mail server", kind=self.kind)
        self.ticket = Ticket.objects.create(
            title="Mail is down", description="body", created_by=self.agent
        )

    def test_a_link_left_behind_by_a_bulk_delete_is_removable_from_the_panel(self):
        link = add_link(
            self.agent, ("ticket", str(self.ticket.pk)), ("item", str(self.item.pk)), "affects"
        )
        # What the receivers can't see: an id left in the table by a delete that
        # skipped them - no ticket resolves it, so the panel hides the row.
        DynamicLink.objects.filter(pk=link.pk).update(source_id="999999")

        self.client.force_login(self.agent)
        response = self.client.post(reverse("links:links-remove", args=[link.pk]))

        self.assertEqual(response.status_code, 204)
        self.assertFalse(DynamicLink.objects.filter(pk=link.pk).exists())

    def test_a_link_to_a_live_object_out_of_view_is_not_removable(self):
        register_type("secret", _AdminOnlyResolver())
        self.addCleanup(_TYPES.pop, "secret", None)
        link = DynamicLink.objects.create(
            source_type="ticket",
            source_id=str(self.ticket.pk),
            target_type="secret",
            target_id="7",
        )

        self.client.force_login(self.agent)
        response = self.client.post(reverse("links:links-remove", args=[link.pk]))

        self.assertNotEqual(response.status_code, 204)
        self.assertTrue(DynamicLink.objects.filter(pk=link.pk).exists())

    def test_a_link_with_both_ends_out_of_view_is_not_removable(self):
        link = add_link(
            self.agent, ("ticket", str(self.ticket.pk)), ("item", str(self.item.pk)), "affects"
        )
        DynamicLink.objects.filter(pk=link.pk).update(source_id="999998", target_id="999999")

        self.client.force_login(self.agent)
        response = self.client.post(reverse("links:links-remove", args=[link.pk]))

        self.assertNotEqual(response.status_code, 204)


class _AdminOnlyResolver(Resolver):
    """An object type only admins can see: id 7 exists."""

    def resolve(self, ids, user):
        if getattr(user, "role", "") != "admin":
            return {}
        return {i: LinkTarget(type="secret", id=i, label=i) for i in ids if i == "7"}

    def search(self, q, user, limit):
        return []


class PruneKeepsLiveLinksTests(TestCase):
    def test_a_live_end_agents_cannot_see_is_kept(self):
        make_user("coral", "admin")
        agent = make_user("aria", "agent")
        register_type("secret", _AdminOnlyResolver())
        self.addCleanup(_TYPES.pop, "secret", None)
        ticket = Ticket.objects.create(title="t", description="b", created_by=agent)
        DynamicLink.objects.create(
            source_type="ticket", source_id=str(ticket.pk), target_type="secret", target_id="7"
        )
        gone = DynamicLink.objects.create(
            source_type="ticket", source_id=str(ticket.pk), target_type="secret", target_id="8"
        )

        self.assertEqual(prune_links(), {"secret": 1})
        self.assertEqual(DynamicLink.objects.count(), 1)
        self.assertFalse(DynamicLink.objects.filter(pk=gone.pk).exists())
