"""The API, reports, dashboards, wiki, items and projects of one organization are
not there for another's staff (issue #16, phase 16.4)."""

import json
from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.api.models import ApiKey, Webhook, WebhookDelivery
from apps.dashboards.data import widget_data
from apps.dashboards.models import Dashboard
from apps.dashboards.widgets import WIDGET_REGISTRY
from apps.items.models import Item, ItemKind
from apps.links.models import DynamicLink
from apps.links.pruning import is_gone, prune_links
from apps.links.registry import get_resolver
from apps.links.service import add_link, links_for
from apps.portals.models import Portal
from apps.projects import service as projects
from apps.reports.compute import compute
from apps.reports.models import Report
from apps.reports.widgets import REPORT_WIDGETS
from apps.tenancy.models import OrganizationMembership
from apps.tickets.models import SavedView, Ticket, TicketMessage
from apps.vigil.move import movable_items
from apps.wiki.markdown import render
from apps.wiki.models import Page, PageAttachment, Space
from apps.wiki.service import (
    backlinks_for,
    link_pages_of,
    needs_attention,
    save_page_links,
    suggest_pages,
)

from .test_config_scoping import TwoOrganizations


class OneOfEach(TwoOrganizations):
    """Organization B owns one of everything; A owns next to nothing."""

    def setUp(self):
        super().setUp()
        org = self.org_b
        self.kind = ItemKind.objects.create(organization=org, name="Beacon", is_device_like=True)
        self.item = Item.objects.create(
            organization=org, kind=self.kind, name="Beta beacon", vigil_host_id="77"
        )
        self.project = projects.create_project(self.admin_b, "BET", "Beta plan", organization=org)
        self.issue = projects.create_issue(
            self.admin_b, self.project, title="Beta issue", type="task"
        )
        self.space = Space.objects.create(organization=org, name="Beta space")
        self.page = Page.objects.create(
            space=self.space, title="Beta page", body="secret", is_published_to_help_center=True
        )
        self.file = PageAttachment.objects.create(
            page=self.page, file=SimpleUploadedFile("a.txt", b"x"), original_name="a.txt"
        )
        self.report = Report.objects.create(
            organization=org,
            owner=self.admin_b,
            name="Beta report",
            shared=True,
            widgets=[{"kind": "ticket_volume", "x": 0, "y": 0, "w": 6, "h": 4}],
        )
        self.board = Dashboard.objects.create(
            organization=org, owner=self.admin_b, name="Beta board", shared=True
        )
        self.view = SavedView.objects.create(
            organization=org, owner=self.admin_b, name="Beta view", is_shared=True, query="search="
        )
        self.theirs = self.ticket(org)
        self.ours = self.ticket(self.org_a)


class PagesOfAnotherOrganizationTests(OneOfEach):
    def urls(self):
        ref = (self.project.key, self.issue.number)
        yield from (
            reverse(f"wiki:{name}", args=[self.page.slug])
            for name in ("page_detail", "page_edit", "page_history", "page_delete")
        )
        yield reverse("wiki:space_detail", args=[self.space.slug])
        yield reverse("wiki:space_edit", args=[self.space.slug])
        yield reverse("wiki:attachment_download", args=[self.file.pk])
        yield reverse("help:article", args=[self.page.slug])
        for name in ("item_detail", "item_edit", "item_delete"):
            yield reverse(f"items:{name}", args=[self.item.pk])
        for name in ("board", "board_data", "backlog", "backlog_data", "reports"):
            yield reverse(f"projects:{name}", args=[self.project.key])
        for name in ("project_settings", "issue_create", "reports_cost_csv"):
            yield reverse(f"projects:{name}", args=[self.project.key])
        yield reverse("projects:issue_detail", args=[ref])
        yield reverse("projects:issue_edit", args=[ref])
        yield reverse("reports:report_page", args=[self.report.pk])
        yield reverse("reports:report_edit", args=[self.report.pk])
        yield reverse("reports:api_detail", args=[self.report.pk])
        yield reverse("reports:report_data", args=[self.report.pk, 0])
        yield reverse("reports:report_data_csv", args=[self.report.pk, 0])
        yield reverse("dashboards:dashboard-detail", args=[self.board.pk])

    def test_each_is_404_there_and_open_at_home(self):
        for url in self.urls():
            with self.subTest(url=url):
                self.client.force_login(self.admin_b)
                self.assertIn(self.client.get(url).status_code, (200, 302))
                self.client.force_login(self.admin_a)
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_writes_are_404_too(self):
        ref = (self.project.key, self.issue.number)
        self.client.force_login(self.admin_a)
        for url in (
            reverse("wiki:page_move", args=[self.page.slug]),
            reverse("wiki:page_attach", args=[self.page.slug]),
            reverse("items:item_link_host", args=[self.item.pk]),
            reverse("items:kind_delete", args=[self.kind.pk]),
            reverse("projects:board_move", args=[self.project.key]),
            reverse("projects:backlog_rank", args=[self.project.key]),
            reverse("projects:sprint_create", args=[self.project.key]),
            reverse("projects:issue_move", args=[ref]),
            reverse("projects:issue_comment", args=[ref]),
            reverse("reports:report_schedule", args=[self.report.pk]),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url, {"name": "x"}).status_code, 404)

        api = APIClient()
        api.force_login(self.admin_a)
        layout = reverse("dashboards:dashboard-layout", args=[self.board.pk])
        share = reverse("dashboards:dashboard-share", args=[self.board.pk])
        self.assertEqual(api.put(layout, {"widgets": []}, format="json").status_code, 404)
        self.assertEqual(api.post(share, {"shared": False}, format="json").status_code, 404)

    def test_lists_do_not_name_them(self):
        self.client.force_login(self.admin_a)
        ours = Report.objects.create(organization=self.org_a, owner=self.admin_a, name="Ours")
        plan = projects.create_project(self.admin_a, "OUR", "Our plan", organization=self.org_a)
        Portal.objects.all().delete()  # /help/ is its own page only without one
        for url in (
            reverse("reports:report_edit", args=[ours.pk]),
            reverse("projects:issue_create", args=[plan.key]) + f"?parent={self.issue.key}",
            reverse("wiki:home") + "?q=beta",
            reverse("wiki:tree"),
            reverse("help:home") + "?q=beta",
            reverse("wiki:page_new"),
            reverse("items:item_list"),
            reverse("items:item_create"),
            reverse("items:kind_list"),
            reverse("projects:project_list"),
            reverse("projects:project_create"),
            reverse("projects:rates"),
            reverse("reports:reports_home"),
            reverse("reports:api_index"),
            reverse("dashboards:dashboard-list"),
            reverse("dashboards:dashboard-options-saved-view"),
            reverse("dashboards:dashboard-options-project"),
            reverse("tickets:ticket_detail", args=[self.ours.pk]),
            reverse("tickets:global_search") + "?q=beta",
        ):
            with self.subTest(url=url):
                answer = self.client.get(url)
                self.assertEqual(answer.status_code, 200)
                text = answer.content.decode()
                for name in ("Beta page", "Beta space", "Beacon", "Beta plan", "Beta issue"):
                    self.assertNotIn(name, text)
                for name in ("Beta report", "Beta board", "Beta view", ">ben<"):
                    self.assertNotIn(name, text)

    def test_what_is_made_belongs_to_the_organization_it_was_made_in(self):
        self.client.force_login(self.admin_b)
        self.client.post(reverse("wiki:space_create"), {"name": "Runbooks"})
        self.assertEqual(Space.objects.get(name="Runbooks").organization, self.org_b)
        self.client.post(
            reverse("projects:project_create"), {"key": "NEW", "name": "New", "method": "scrum"}
        )
        self.assertEqual(self.org_b.pk, type(self.project).objects.get(key="NEW").organization_id)
        self.client.post(reverse("reports:report_create"), {"name": "Ours", "range_days": "30"})
        self.assertEqual(Report.objects.latest("created_at").organization, self.org_b)
        self.client.post(reverse("items:item_create"), {"name": "Lamp", "kind": self.kind.pk})
        self.assertEqual(Item.objects.get(name="Lamp").organization, self.org_b)

    def test_two_organizations_may_use_the_same_names(self):
        ours = ItemKind.objects.create(organization=self.org_a, name="Beacon")
        self.assertNotEqual(ours.slug, self.kind.slug)
        ours = Space.objects.create(organization=self.org_a, name="Beta space")
        self.assertNotEqual(ours.slug, self.space.slug)

    def test_a_kind_may_repeat_their_name_but_not_ours(self):
        self.client.force_login(self.admin_a)
        ItemKind.objects.filter(pk=self.kind.pk).update(order=90)
        fields = {"name": "Beacon", "icon_color": "sky", "vigil_device_type": ""}
        for _ in range(2):
            self.client.post(reverse("items:kind_list"), fields)
        ours = ItemKind.objects.get(organization=self.org_a, name="Beacon")
        self.assertLess(ours.order, 90)

    def test_an_item_cannot_take_another_organizations_kind(self):
        self.client.force_login(self.admin_a)
        self.client.post(reverse("items:item_create"), {"name": "Stolen", "kind": self.kind.pk})
        self.assertFalse(Item.objects.filter(name="Stolen").exists())

    def test_a_ticket_does_not_escalate_into_their_project(self):
        self.client.force_login(self.admin_a)
        self.client.post(
            reverse("projects:escalate", args=[self.ours.pk]), {"project": self.project.key}
        )
        self.assertEqual(self.project.issues.count(), 1)


class ApiKeyTests(OneOfEach):
    def setUp(self):
        super().setUp()
        # In both organizations, so only the key can keep them apart.
        OrganizationMembership.objects.create(user=self.admin_a, organization=self.org_b)
        raw = self.key("A")
        self.api = APIClient(headers={"Authorization": f"Api-Key {raw}"})

    def key(self, name):
        org = {"A": self.org_a, "B": self.org_b}[name]
        return ApiKey.objects.create(name=name, user=self.admin_a, organization=org).raw_key

    def test_ticket_of_other_org_is_404_and_not_listed(self):
        listed = self.api.get("/api/v1/tickets/").json()
        rows = listed["results"] if isinstance(listed, dict) else listed
        self.assertEqual([row["id"] for row in rows], [self.ours.pk])
        url = f"/api/v1/tickets/{self.theirs.pk}/"
        self.assertEqual(self.api.get(url).status_code, 404)
        self.assertEqual(self.api.patch(url, {"title": "x"}, format="json").status_code, 404)
        self.assertEqual(
            self.api.post(f"{url}messages/", {"body": "x"}, format="json").status_code, 404
        )

    def test_a_created_ticket_joins_the_keys_organization(self):
        raw = self.key("B")
        api = APIClient(headers={"Authorization": f"Api-Key {raw}"})
        made = api.post("/api/v1/tickets/", {"title": "N", "description": "d"}, format="json")
        self.assertEqual(made.status_code, 201)
        self.assertEqual(Ticket.objects.get(pk=made.json()["id"]).organization, self.org_b)

    def test_a_key_stops_when_its_user_leaves_the_organization(self):
        raw = self.key("B")
        api = APIClient(headers={"Authorization": f"Api-Key {raw}"})
        self.assertEqual(api.get("/api/v1/tickets/").status_code, 200)
        OrganizationMembership.objects.filter(user=self.admin_a).delete()
        self.assertEqual(api.get("/api/v1/tickets/").status_code, 401)

    def test_vigil_gets_only_the_keys_organization(self):
        ours = Item.objects.create(name="Our box", kind=self.own_kind(), vigil_host_id="77")
        for end in (("ticket", self.theirs.pk), ("item", self.item.pk), ("page", self.page.pk)):
            add_link(self.admin_b, (end[0], str(end[1])), ("vigil:host", "77"), "affects")
        answer = self.api.get("/api/v1/vigil/links/?type=host&id=77").json()
        self.assertEqual([row["id"] for row in answer["items"]], [str(ours.pk)])
        self.assertEqual(answer["links"], [])

        tile = self.api.get("/api/v1/vigil/widgets/stat_tile/?metric=open").json()
        self.assertEqual(tile["data"]["value"], 1)

    def own_kind(self):
        return ItemKind.objects.create(organization=self.org_a, name="Box", is_device_like=True)

    def test_webhook_not_fired_for_other_org(self):
        ours = Webhook.objects.create(
            organization=self.org_a, name="A", url="https://a.example", events=["ticket.created"]
        )
        Webhook.objects.create(
            organization=self.org_b, name="B", url="https://b.example", events=["ticket.created"]
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.ticket(self.org_a)
        self.assertEqual([row.webhook for row in WebhookDelivery.objects.all()], [ours])


class NumbersTests(OneOfEach):
    def test_widgets_count_one_organization(self):
        for org, admin in ((self.org_a, self.admin_a), (self.org_b, self.admin_b)):
            self.ticket(org, assigned_to=admin)
        for kind in ("tickets_by_status", "tickets_by_priority"):
            data = widget_data(kind, {}, self.admin_a, self.org_a)["data"]
            self.assertEqual(sum(data["series"][0]["values"]), 2, kind)
        load = json.dumps(widget_data("agent_load", {}, self.admin_a, self.org_a))
        self.assertIn("ada", load)
        self.assertNotIn("ben", load)

    def fill(self, org, person):
        """Work of every kind the numbers are made of, in one organization."""
        now = timezone.now()
        due = {"first_response_due": now, "resolution_due": now - timedelta(hours=1)}
        self.ticket(org, assigned_to=person, priority="critical", **due)
        for status in ("resolved", "closed"):
            done = self.ticket(org, assigned_to=person, status=status, closed_at=now, **due)
            TicketMessage.objects.create(ticket=done, author=person, body="Fixed")
        project = projects.create_project(
            self.admin_b, f"F{org.pk}", f"Fill {org.slug}", lead=person, organization=org
        )
        projects.create_issue(
            self.admin_b, project, title=f"In {org.slug}", type="task", assignee=person
        )
        space = Space.objects.create(organization=org, name=f"Fill {org.slug}")
        Page.objects.create(space=space, title=f"About {org.slug}", views=9)

    def numbers(self, person, report, view):
        settings = [("ticket_list", {"saved_view": str(view.pk)}), ("ticket_list", {})]
        settings += [
            ("stat_tile", {"stat": stat})
            for stat in WIDGET_REGISTRY["stat_tile"]["settings"]["stat"]["options"]
        ]
        settings += [(kind, {}) for kind in WIDGET_REGISTRY]
        tiles = [widget_data(kind, chosen, person, self.org_a) for kind, chosen in settings]
        cards = [
            compute(report, i, person) for i, card in enumerate(report.widgets) if card["kind"]
        ]
        return tiles + cards

    def test_nothing_in_another_organization_changes_a_number(self):
        # Someone who works in both, so nothing but the organization keeps them apart.
        both = self.person("cy", "admin", self.org_a)
        OrganizationMembership.objects.create(user=both, organization=self.org_b)
        view = SavedView.objects.create(
            organization=self.org_a, owner=both, name="All", query="search=T"
        )
        report = Report.objects.create(
            organization=self.org_a,
            owner=both,
            name="Ours",
            # That card is about the clients the reader works for, on purpose; who
            # may have it is tested with the CRM.
            widgets=[{"kind": kind} for kind in REPORT_WIDGETS if kind != "crm_tickets_by_client"],
        )
        empty = json.dumps(self.numbers(both, report, view), default=str)
        self.fill(self.org_b, both)
        self.assertEqual(json.dumps(self.numbers(both, report, view), default=str), empty)
        self.fill(self.org_a, both)
        self.assertNotEqual(json.dumps(self.numbers(both, report, view), default=str), empty)

    def test_a_widget_refuses_another_organizations_view_project_and_report(self):
        for kind, settings in (
            ("ticket_list", {"saved_view": str(self.view.pk)}),
            ("project_cost", {"project": self.project.key}),
            ("report_chart", {"card": f"{self.report.pk}:0"}),
        ):
            with self.subTest(kind=kind):
                text = json.dumps(widget_data(kind, settings, self.admin_a, self.org_a))
                self.assertNotIn("Beta", text)
                self.assertNotIn("BET", text)
                if kind == "ticket_list":
                    self.assertIn("no longer exists", text)

    def test_every_report_card_leaves_the_other_organization_out(self):
        report = Report.objects.create(organization=self.org_a, owner=self.admin_a, name="Ours")
        # Rows that slipped in before, or through the admin, still count for nothing.
        report.projects.add(self.project)
        report.saved_views.add(self.view)
        self.ticket(self.org_b, assigned_to=self.admin_b)
        for kind, entry in REPORT_WIDGETS.items():
            with self.subTest(kind=kind):
                report.widgets = [{"kind": kind, "chart": entry["charts"][0]}]
                text = json.dumps(compute(report, 0, self.admin_a), default=str)
                for name in ("ben", "Beta page", "BET"):
                    self.assertNotIn(name, text)

    def test_a_report_cannot_name_their_sources(self):
        self.client.force_login(self.admin_a)
        for key, row in (("projects", self.project), ("saved_views", self.view)):
            answer = self.client.post(
                reverse("reports:api_index"),
                json.dumps({"name": "R", "range_days": 30, key: [row.pk]}),
                content_type="application/json",
            )
            self.assertEqual(answer.status_code, 400, key)


class LinkTests(OneOfEach):
    ENDS = ("ticket", "item", "page", "card", "project")

    def end(self, kind):
        rows = (self.theirs, self.item, self.page, self.issue, self.project)
        return dict(zip(self.ENDS, rows, strict=True))[kind]

    def test_no_resolver_shows_another_organizations_object(self):
        for kind in self.ENDS:
            row = self.end(kind)
            pk, resolver = str(row.pk), get_resolver(kind)
            word = getattr(row, "title", None) or row.name
            with self.subTest(kind=kind):
                self.assertIn(pk, resolver.resolve([pk], self.admin_b))
                self.assertIn(pk, [t.id for t in resolver.search(word, self.admin_b, 9)])
                self.assertIn(pk, [t.id for t in resolver.recent(self.admin_b, 9)])
                self.assertIsNotNone(resolver.preview(pk, self.admin_b))
                self.assertEqual(resolver.resolve([pk], self.admin_a), {})
                self.assertNotIn(pk, [t.id for t in resolver.search(word, self.admin_a, 9)])
                self.assertNotIn(pk, [t.id for t in resolver.recent(self.admin_a, 9)])
                self.assertIsNone(resolver.preview(pk, self.admin_a))

        self.assertEqual(get_resolver("card").resolve([self.issue.key], self.admin_a), {})

    def test_pruning_keeps_links_of_every_organization(self):
        # The first admin works in A only; that B's rows are hidden is no reason to drop them.
        self.assertLess(self.admin_a.pk, self.admin_b.pk)
        for kind in self.ENDS[1:]:
            add_link(
                self.admin_b,
                ("ticket", str(self.theirs.pk)),
                (kind, str(self.end(kind).pk)),
                "relates_to",
            )
        before = DynamicLink.objects.count()
        self.assertEqual(prune_links(), {})
        self.assertEqual(DynamicLink.objects.count(), before)
        self.assertFalse(is_gone("card", self.issue.key))
        self.assertTrue(is_gone("card", "BET-999"))

    def test_a_link_across_organizations_hides_its_far_end(self):
        both = self.person("cy", "agent", self.org_a)
        OrganizationMembership.objects.create(user=both, organization=self.org_b)
        ends = ("ticket", str(self.ours.pk)), ("page", str(self.page.pk))
        add_link(both, *ends, "relates_to")
        self.assertEqual(len(links_for(*ends[0], both)), 1)
        shown = [v.other for v in links_for(*ends[0], self.admin_a) if v.other.available]
        self.assertEqual(shown, [])


class WikiTextTests(OneOfEach):
    def test_a_wikilink_names_a_page_of_its_own_organization(self):
        both = self.person("cy", "agent", self.org_a)
        OrganizationMembership.objects.create(user=both, organization=self.org_b)
        body = "[[Beta page]]"
        url = self.page.get_absolute_url()
        self.assertIn(url, render(body, user=self.admin_b, organization=self.org_b))
        self.assertNotIn(url, render(body, user=both, organization=self.org_a))
        self.assertNotIn(url, render(body, user=self.admin_a))
        self.assertIn(url, render(body, user=both))
        self.assertNotIn("Beta plan", render(f"[[project:{self.project.pk}]]", user=self.admin_a))

    def test_backlinks_suggestions_and_attention_stay_home(self):
        space = Space.objects.create(organization=self.org_a, name="Ours")
        ours = Page.objects.create(space=space, title="Beta page", body="[[Beta page]]")
        Page.objects.create(space=space, title="Points", body="[[Beta page]]")
        self.assertEqual(backlinks_for(self.page), [])
        self.assertEqual([p.title for p in backlinks_for(ours)], ["Points"])
        found = {page for page, _ in needs_attention(self.org_a, limit=50)}
        self.assertNotIn(self.page, found)
        self.assertIn(ours, found)
        self.ours.title = "Beta page is down"
        self.assertNotIn(self.page, suggest_pages(self.ours, self.admin_a, limit=50))
        self.theirs.title = "Beta page is down"
        self.assertIn(self.page, suggest_pages(self.theirs, self.admin_b, limit=50))

    def test_a_wikilink_makes_no_link_into_another_organization(self):
        both = self.person("cy", "agent", self.org_a)
        OrganizationMembership.objects.create(user=both, organization=self.org_b)
        space = Space.objects.create(organization=self.org_a, name="Ours")
        ours = Page.objects.create(space=space, title="Points", body="[[Beta page]]")
        save_page_links(ours, both)
        self.assertFalse(DynamicLink.objects.exists())

    def test_a_page_at_the_far_end_of_a_link_stays_hidden(self):
        both = self.person("cy", "agent", self.org_a)
        OrganizationMembership.objects.create(user=both, organization=self.org_b)
        end = ("ticket", str(self.ours.pk))
        add_link(both, end, ("page", str(self.page.pk)), "relates_to")
        self.assertEqual(link_pages_of(*end, both), [self.page])
        self.assertEqual(link_pages_of(*end, self.admin_a), [])

        space = Space.objects.create(organization=self.org_b, name="More")
        page = Page.objects.create(space=space, title="Linked", owner=self.admin_b)
        add_link(both, end, ("page", str(page.pk)), "relates_to")
        found = {each.pk for each, _ in needs_attention(self.org_b, limit=50)}
        self.assertNotIn(page.pk, found)  # the open ticket is another organization's

    def test_kb_article_from_other_org_is_404(self):
        customer = self.person("cus", "customer", self.org_a)
        url = reverse("help:article", args=[self.page.slug])
        legacy = reverse("help:legacy", args=[self.page.slug])
        self.client.force_login(customer)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(legacy).status_code, 404)
        self.client.force_login(self.person("cub", "customer", self.org_b))
        self.assertEqual(self.client.get(url).status_code, 200)


class MoveToVigilTests(OneOfEach):
    def test_only_the_organizations_own_devices_are_moved(self):
        self.assertEqual(list(movable_items(self.org_a)), [])
        self.assertEqual(list(movable_items(self.org_b)), [self.item])
