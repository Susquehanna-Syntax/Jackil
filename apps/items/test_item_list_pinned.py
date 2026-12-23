from datetime import date, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.items import views as items_views
from apps.items.models import Item, ItemKind
from apps.links.service import add_link
from apps.tickets.models import Ticket


class ItemListPinnedTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user(
            "item-list-agent", "item-list-agent@x.com", "pw", role="agent"
        )
        self.colleague = User.objects.create_user(
            "item-list-colleague", "item-list-colleague@x.com", "pw", role="agent"
        )
        self.client.force_login(self.agent)
        self.server = ItemKind.objects.get(name="Server")
        self.service = ItemKind.objects.get(name="Service")
        self.url = reverse("items:item_list")

    def test_combined_local_filters_keep_every_rule(self):
        today = date.today()
        ticket = Ticket.objects.create(
            title="Open item ticket", description="body", created_by=self.agent, status="open"
        )
        matching = Item.objects.create(
            name="Matching",
            kind=self.server,
            owner=self.agent,
            notes="needle",
            warranty_end=today + timedelta(days=10),
        )
        wrong_owner = Item.objects.create(
            name="Wrong owner",
            kind=self.server,
            owner=self.colleague,
            notes="needle",
            warranty_end=today + timedelta(days=10),
        )
        no_open_ticket = Item.objects.create(
            name="No open ticket",
            kind=self.server,
            owner=self.agent,
            notes="needle",
            warranty_end=today + timedelta(days=10),
        )
        expired = Item.objects.create(
            name="Expired",
            kind=self.server,
            owner=self.agent,
            notes="needle",
            warranty_end=today - timedelta(days=1),
        )
        wrong_kind = Item.objects.create(
            name="Wrong kind",
            kind=self.service,
            owner=self.agent,
            notes="needle",
            warranty_end=today + timedelta(days=10),
        )
        for item in (matching, wrong_owner, expired, wrong_kind):
            add_link(
                self.agent,
                ("item", str(item.pk)),
                ("ticket", str(ticket.pk)),
                "affects",
            )

        response = self.client.get(
            self.url,
            {
                "partial": "1",
                "q": "needle",
                "kind": "server",
                "warranty": "1",
                "mine": "1",
                "open_tickets": "1",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["items"]), [matching])
        self.assertNotIn(no_open_ticket, response.context["items"])

    def test_vigil_tab_bypasses_local_filters_and_hides_chips(self):
        local = Item.objects.create(name="Local", kind=self.server, owner=self.agent)
        remote_rows = [{"label": "Remote host"}]
        tab = {
            "label": "Hosts",
            "note": "from Vigil",
            "colour": "sky",
            "value": "vigil-host",
            "url": "?kind=vigil-host",
        }
        with (
            patch.object(items_views, "_vigil_rows", return_value=(remote_rows, "")),
            patch.object(items_views, "_vigil_tab", return_value=tab),
        ):
            response = self.client.get(
                self.url,
                {"partial": "1", "kind": "vigil-host", "q": "needle", "mine": "1"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["vigil_rows"], remote_rows)
        self.assertEqual(response.context["vigil_kind"], "vigil-host")
        self.assertEqual(response.context["chips"], [])
        self.assertEqual(list(response.context["items"]), [local])
