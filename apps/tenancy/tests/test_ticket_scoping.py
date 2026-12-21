"""Ticket views scoped to the request's organization (issue #16, phase 16.2).

The request's organization comes from the server-side session or membership —
never from a client parameter — and a ticket from another organization is a
404, not a permission redirect.
"""

from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Department, User
from apps.items.models import Item, ItemKind
from apps.tenancy.models import Organization, OrganizationMembership
from apps.tickets.models import Attachment, Ticket, TicketMessage, TicketRating
from apps.tickets.permissions import can_view_ticket
from apps.timetracking.models import TimeEntry


def make_org(slug, prefix=None):
    return Organization.objects.create(
        name=slug.title(), slug=slug, ticket_key_prefix=(prefix or slug[:3]).upper()
    )


class TicketScopingTest(TestCase):
    """Staff with two memberships see exactly one organization at a time."""

    def setUp(self):
        self.org_a = Organization.default()
        self.org_b = make_org("beta")
        self.customer = User.objects.create_user("cara", password="pw", role="customer")
        self.agent = User.objects.create_user("adam", password="pw", role="agent")
        OrganizationMembership.objects.create(user=self.agent, organization=self.org_a)
        OrganizationMembership.objects.create(user=self.agent, organization=self.org_b)
        self.ticket_a = Ticket.objects.create(
            title="Alpha printer", description="in A", created_by=self.customer
        )
        self.ticket_b = Ticket.objects.create(
            title="Beta printer",
            description="in B",
            created_by=self.customer,
            organization=self.org_b,
        )
        self.client.force_login(self.agent)

    def use_org(self, org):
        session = self.client.session
        session["org_id"] = org.pk
        session.save()

    def test_other_org_ticket_detail_is_404(self):
        self.use_org(self.org_a)
        self.assertEqual(
            self.client.get(reverse("tickets:ticket_detail", args=[self.ticket_a.pk])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("tickets:ticket_detail", args=[self.ticket_b.pk])).status_code,
            404,
        )
        # After the switch the roles reverse.
        self.use_org(self.org_b)
        self.assertEqual(
            self.client.get(reverse("tickets:ticket_detail", args=[self.ticket_b.pk])).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(reverse("tickets:ticket_detail", args=[self.ticket_a.pk])).status_code,
            404,
        )

    def test_ticket_list_excludes_other_org(self):
        self.use_org(self.org_a)
        page = self.client.get(reverse("tickets:ticket_list"))
        self.assertContains(page, "Alpha printer")
        self.assertNotContains(page, "Beta printer")
        self.use_org(self.org_b)
        page = self.client.get(reverse("tickets:ticket_list"))
        self.assertContains(page, "Beta printer")
        self.assertNotContains(page, "Alpha printer")

    def test_ticket_create_stamps_request_org(self):
        self.use_org(self.org_b)
        created = self.client.post(
            reverse("tickets:ticket_create"), {"title": "Fresh ticket", "description": "Body"}
        )
        self.assertEqual(created.status_code, 302)
        ticket = Ticket.objects.get(title="Fresh ticket")
        self.assertEqual(ticket.organization_id, self.org_b.pk)

    def test_ticket_export_excludes_other_org(self):
        patcher = patch("apps.licensing.service.has_feature", side_effect=lambda slug: True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.use_org(self.org_a)
        csv_body = self.client.get(reverse("tickets:ticket_export")).content.decode()
        self.assertIn("Alpha printer", csv_body)
        self.assertNotIn("Beta printer", csv_body)
        self.use_org(self.org_b)
        csv_body = self.client.get(reverse("tickets:ticket_export")).content.decode()
        self.assertIn("Beta printer", csv_body)
        self.assertNotIn("Alpha printer", csv_body)

    def test_switch_org_requires_membership(self):
        lone_agent = User.objects.create_user("solo", password="pw", role="agent")
        OrganizationMembership.objects.create(user=lone_agent, organization=self.org_a)
        self.client.force_login(lone_agent)
        denied = self.client.post(reverse("tenancy:switch_org"), {"org_id": self.org_b.pk})
        self.assertEqual(denied.status_code, 403)
        self.assertNotEqual(self.client.session.get("org_id"), self.org_b.pk)
        # The same staff member may switch to an organization they belong to.
        ok = self.client.post(reverse("tenancy:switch_org"), {"org_id": self.org_a.pk})
        self.assertEqual(ok.status_code, 302)
        self.assertEqual(self.client.session.get("org_id"), self.org_a.pk)

    def test_the_organizations_page_offers_the_others_and_switches(self):
        self.use_org(self.org_a)
        page = self.client.get(reverse("tenancy:organizations"))
        self.assertContains(page, "Switch to Beta")
        self.assertNotContains(page, "Switch to Default")
        done = self.client.post(reverse("tenancy:switch_org"), {"org_id": self.org_b.pk})
        self.assertRedirects(done, reverse("tickets:ticket_list"))
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse("tenancy:organizations")).status_code, 403)

    def test_switch_org_is_post_only(self):
        page = self.client.get(reverse("tenancy:switch_org"))
        self.assertEqual(page.status_code, 405)

    def test_customer_locked_to_home_org(self):
        home = User.objects.create_user(
            "kim", password="pw", role="customer", organization=self.org_b
        )
        # A row the customer owns but that lives in the default organization.
        foreign = Ticket.objects.create(
            title="Legacy row", description="pre-scoping", created_by=home, organization=self.org_a
        )
        self.client.force_login(home)
        # A customer cannot switch ...
        denied = self.client.post(reverse("tenancy:switch_org"), {"org_id": self.org_a.pk})
        self.assertEqual(denied.status_code, 403)
        # ... and a planted session value cannot move them either.
        session = self.client.session
        session["org_id"] = self.org_a.pk
        session.save()
        self.assertEqual(
            self.client.get(reverse("tickets:ticket_detail", args=[foreign.pk])).status_code, 404
        )
        page = self.client.get(reverse("tickets:customer_tickets"))
        self.assertNotContains(page, "Legacy row")

    def test_people_and_departments_of_another_org_cannot_be_put_on_a_ticket(self):
        outsider = User.objects.create_user("olga", password="pw", role="agent")
        outsider.organization = self.org_b
        outsider.save()
        foreign = Department.objects.create(name="Beta desk", organization=self.org_b)
        self.use_org(self.org_a)
        pk = self.ticket_a.pk
        found = self.client.get(reverse("tickets:user_search")).json()["users"]
        self.assertEqual([row["username"] for row in found], ["adam"])

        url = reverse("tickets:ticket_assign", args=[pk])
        self.assertEqual(self.client.post(url, {"user_id": outsider.pk}).status_code, 404)
        self.client.post(
            reverse("tickets:ticket_detail", args=[pk]),
            {"action": "manage", "assigned_users": f"{outsider.pk},{self.agent.pk}"},
        )
        self.assertEqual(list(self.ticket_a.assigned_users.all()), [self.agent])

        edit = {"title": "T", "description": "D", "status": "open", "priority": "low"}
        for posted in (foreign.pk, "x"):
            with self.subTest(department=posted):
                body = {**edit, "department": posted}
                page = self.client.post(reverse("tickets:ticket_edit", args=[pk]), body)
                self.assertEqual(page.status_code, 400)
                page = self.client.post(reverse("tickets:ticket_create"), body)
                self.assertEqual(page.status_code, 400)
        self.ticket_a.refresh_from_db()
        self.assertIsNone(self.ticket_a.department_id)
        self.assertEqual(Ticket.objects.count(), 2)

    def test_every_ticket_url_is_a_404_from_another_org(self):
        self.use_org(self.org_a)
        attachment = Attachment.objects.create(
            ticket=self.ticket_b, file="b.txt", original_name="b.txt"
        )
        entry = TimeEntry.objects.create(
            ticket=self.ticket_b, user=self.agent, entry_date="2026-12-01", minutes=5
        )
        pk = self.ticket_b.pk
        for name, arg in (
            ("tickets:ticket_detail", pk),
            ("tickets:ticket_edit", pk),
            ("tickets:ticket_assign", pk),
            ("tickets:ticket_rate", pk),
            ("tickets:attachment_download", attachment.pk),
        ):
            with self.subTest(url=name):
                self.assertEqual(self.client.get(reverse(name, args=[arg])).status_code, 404)
        for name, arg in (
            ("timetracking:ticket-time-add", pk),
            ("timetracking:timer-start", pk),
            ("timetracking:ticket-time-delete", entry.pk),
            ("projects:escalate", pk),
        ):
            with self.subTest(url=name):
                self.assertEqual(self.client.post(reverse(name, args=[arg])).status_code, 404)

    def test_a_timer_can_be_stopped_after_switching(self):
        entry = TimeEntry.objects.create(
            ticket=self.ticket_b,
            user=self.agent,
            entry_date="2026-12-01",
            minutes=0,
            started_at=timezone.now(),
        )
        self.use_org(self.org_a)
        done = self.client.post(reverse("timetracking:timer-stop", args=[entry.pk]))
        self.assertRedirects(done, reverse("tickets:ticket_list"))
        entry.refresh_from_db()
        self.assertIsNotNone(entry.ended_at)

    def test_links_and_time_reports_stop_at_the_persons_organizations(self):
        for ticket in (self.ticket_a, self.ticket_b):
            TimeEntry.objects.create(
                ticket=ticket, user=self.agent, entry_date=timezone.localdate(), minutes=5
            )
        local = User.objects.create_user("lee", password="pw", role="agent")
        self.assertTrue(can_view_ticket(self.agent, self.ticket_b))
        self.assertFalse(can_view_ticket(local, self.ticket_b))
        self.client.force_login(local)
        page = self.client.get(reverse("timetracking:report"), {"group": "organization"})
        self.assertEqual([row["group"] for row in page.context["rows"]], ["Default"])

    def test_the_home_org_needs_no_membership(self):
        local = User.objects.create_user("lee", password="pw", role="agent")
        self.client.force_login(local)
        page = self.client.get(reverse("tickets:ticket_list"))
        self.assertContains(page, "Alpha printer")
        self.assertNotContains(page, "Switch organization")
        # A membership elsewhere adds to it and brings the switcher.
        OrganizationMembership.objects.create(user=local, organization=self.org_b)
        page = self.client.get(reverse("tickets:ticket_list"))
        self.assertContains(page, "Alpha printer")
        self.assertContains(page, "Switch organization")

    def test_losing_a_membership_takes_effect_at_once(self):
        self.use_org(self.org_b)
        self.agent.memberships.filter(organization=self.org_b).delete()
        page = self.client.get(reverse("tickets:ticket_list"))
        self.assertNotContains(page, "Beta printer")
        self.assertContains(page, "Alpha printer")


class ChildRowsFollowParentTest(TestCase):
    """Children of a ticket (and of an ItemKind) inherit its organization."""

    def setUp(self):
        self.org_b = make_org("beta")
        self.customer = User.objects.create_user("cara", password="pw", role="customer")

    def test_child_rows_copy_ticket_organization(self):
        ticket = Ticket.objects.create(
            title="Beta ticket", description="D", created_by=self.customer, organization=self.org_b
        )
        msg = TicketMessage.objects.create(ticket=ticket, body="hello")
        attachment = Attachment.objects.create(
            ticket=ticket, file="beta.txt", original_name="beta.txt"
        )
        rating = TicketRating.objects.create(ticket=ticket, score=5)
        for row in (msg, attachment, rating):
            with self.subTest(row=row.__class__.__name__):
                self.assertEqual(row.organization_id, self.org_b.pk)

    def test_explicit_organization_on_a_child_is_kept(self):
        ticket = Ticket.objects.create(
            title="Beta ticket", description="D", created_by=self.customer, organization=self.org_b
        )
        msg = TicketMessage.objects.create(
            ticket=ticket, body="imported", organization=Organization.default()
        )
        self.assertEqual(msg.organization_id, Organization.default().pk)

    def test_item_copies_kind_organization(self):
        kind = ItemKind.objects.create(name="Beta laptops", organization=self.org_b)
        item = Item.objects.create(name="Laptop 7", kind=kind)
        self.assertEqual(item.organization_id, self.org_b.pk)
        # The default kind keeps default-org items in the default organization.
        plain_kind = ItemKind.objects.create(name="Plain laptops")
        plain = Item.objects.create(name="Laptop 8", kind=plain_kind)
        self.assertEqual(plain.organization_id, Organization.default().pk)
