"""Companies and contacts: who sees them, who changes them, and what a new one brings."""

from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.tenancy.access import in_organization
from apps.tenancy.models import Organization, OrganizationMembership
from apps.tenancy.tests.test_config_scoping import TwoOrganizations
from apps.tenancy.tests.test_ticket_scoping import make_org

from .access import team_of
from .company_page import TOPICS
from .forms import ticket_prefix
from .models import Activity, CompanyProfile, ContactProfile, Deal, Invoice, Quote, Stage

COMPANY = {"name": "Acme Ltd", "status": "lead", "payment_terms_days": 30}
CONTACT = {"first_name": "Cy", "last_name": "Young", "email": "Cy@acme.example"}


class CrmCase(TwoOrganizations):
    """Ada runs the consultancy, Beta is one of its clients, and Gamma is a
    client she is not on the team of."""

    def setUp(self):
        super().setUp()
        self.gamma = make_org("gamma")
        OrganizationMembership.objects.create(user=self.admin_a, organization=self.org_b)
        self.agent = self.person("ann", "agent", self.org_a)
        # On the consultancy's staff as well, while Ben is only Beta's own admin.
        self.boss = self.person("bea", "admin", self.org_a)
        OrganizationMembership.objects.create(user=self.boss, organization=self.org_b)
        OrganizationMembership.objects.create(user=self.agent, organization=self.org_b)
        self.client.force_login(self.admin_a)

    def get(self, name, *args, **query):
        return self.client.get(reverse(f"crm:{name}", args=args), query)

    def post(self, name, *args, data):
        return self.client.post(reverse(f"crm:{name}", args=args), data)

    def contact(self, **data):
        self.post("contact_create", "beta", data=CONTACT | data)
        return User.objects.get(email=(CONTACT | data)["email"].lower())


class DoorTests(CrmCase):
    def urls(self):
        customer = self.ticket(self.org_b).created_by_id
        yield from (reverse("crm:company_list"), reverse("crm:company_create"))
        for name in ("company_detail", "company_edit", "contact_create"):
            yield reverse(f"crm:{name}", args=["beta"])
        for name in ("activity_log", "follow_up_create"):
            yield reverse(f"crm:{name}", args=["beta"])
        for topic in TOPICS:
            yield reverse("crm:company_topic", args=["beta", topic])
        for name in ("today", "deal_list", "follow_up_new", "pipeline", "forecast", "deal_create"):
            yield reverse(f"crm:{name}")
        yield reverse("crm:company_deal_create", args=["beta"])
        deal = Deal.objects.create(organization=self.org_b, title="x", stage=Stage.objects.first())
        yield reverse("crm:quote_create", args=["beta"])
        quote = Quote.objects.create(
            organization=self.org_b, number="Q-1", title="x", valid_until=timezone.localdate()
        )
        for name in ("quote_detail", "quote_edit", "quote_file"):
            yield reverse(f"crm:{name}", args=[quote.pk])
        for name in ("quote_list", "quote_new", "settings", "settings_logo", "tax_rate_create"):
            yield reverse(f"crm:{name}")
        for name in ("catalog", "catalog_create"):
            yield reverse(f"crm:{name}")
        for name in ("deal_detail", "deal_edit", "deal_move"):
            yield reverse(f"crm:{name}", args=[deal.pk])
        task = Activity.objects.create(organization=self.org_b, kind="task", subject="x")
        yield reverse("crm:activity_edit", args=[task.pk])
        for name in ("contact_detail", "contact_edit"):
            yield reverse(f"crm:{name}", args=[customer])

    def test_a_clients_own_staff_are_kept_out(self):
        urls = list(self.urls())
        invoice = Invoice.objects.create(
            organization=self.org_b, status="sent", due_date=timezone.localdate()
        )
        urls += [
            reverse(f"crm:invoice_{name}", args=[invoice.pk]) for name in ("void", "credit", "file")
        ]
        urls += [reverse("crm:payment_create", args=[invoice.pk]), reverse("crm:invoice_list")]
        for role in ("admin", "agent"):
            person = self.person(f"beta-{role}", role, self.org_b)
            self.client.force_login(person)
            for url in urls:
                with self.subTest(role=role, url=url):
                    self.assertEqual(self.client.get(url).status_code, 403)
                    self.assertEqual(self.client.post(url).status_code, 403)
            page = self.client.get(
                reverse("tickets:ticket_detail", args=[self.ticket(self.org_b).pk])
            )
            self.assertEqual(page.status_code, 200)
            self.assertNotContains(page, "/crm/")
            self.assertNotIn(person, team_of(self.org_b))
            # Working for the consultancy too is what lets them in.
            OrganizationMembership.objects.create(user=person, organization=self.org_a)
            self.client.force_login(User.objects.get(pk=person.pk))
            self.assertEqual(self.get("company_detail", "beta").status_code, 200)
            self.assertIn(person, team_of(self.org_b))
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, "sent")

    def test_without_business_every_page_says_so_and_nothing_links_there(self):
        urls = list(self.urls())
        page = reverse("tickets:ticket_list")
        self.assertContains(self.client.get(page), reverse("crm:today"))
        with patch("apps.licensing.service.has_feature", return_value=False):
            for url in urls:
                with self.subTest(url=url):
                    self.assertEqual(self.client.get(url).status_code, 402)
                    self.assertEqual(self.client.post(url).status_code, 402)
            self.assertNotContains(self.client.get(page), reverse("crm:today"))

    def test_customers_are_kept_out(self):
        urls = list(self.urls())
        self.client.force_login(self.person("cat", "customer", self.org_b))
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(urls[0]).status_code, 302)

    def test_a_company_you_are_not_on_the_team_of_is_not_there(self):
        theirs = self.ticket(self.gamma).created_by
        page = self.get("company_list")
        self.assertContains(page, "Beta")
        self.assertNotContains(page, "Gamma")
        self.assertEqual(self.get("company_detail", "gamma").status_code, 404)
        self.assertEqual(self.get("contact_detail", theirs.pk).status_code, 404)
        self.assertEqual(self.post("contact_edit", theirs.pk, data=CONTACT).status_code, 404)

    def test_staff_and_the_consultancy_itself_are_not_contacts_or_companies(self):
        self.assertEqual(self.get("company_detail", self.org_a.slug).status_code, 404)
        self.assertEqual(self.get("contact_detail", self.admin_b.pk).status_code, 404)


class CompanyTests(CrmCase):
    def test_a_new_company_is_an_organization_with_its_team(self):
        owner = self.person("oli", "agent", self.org_a)
        self.post("company_create", data=COMPANY | {"account_owner": owner.pk})
        acme = Organization.objects.get(name="Acme Ltd")
        self.assertEqual((acme.slug, acme.ticket_key_prefix), ("acme-ltd", "ACMEL"))
        self.assertEqual((acme.crm.status, acme.crm.created_by), ("lead", self.admin_a))
        for person in (owner, self.admin_a):
            self.assertTrue(in_organization(User.objects.get(pk=person.pk), acme.pk))
        self.assertFalse(in_organization(self.agent, acme.pk))

    def test_only_the_consultancys_admins_add_or_rename_one(self):
        self.client.force_login(self.agent)
        self.assertEqual(self.post("company_create", data=COMPANY).status_code, 403)
        self.assertNotContains(self.get("company_list"), reverse("crm:company_create"))
        self.post("company_edit", "beta", data=COMPANY | {"status": "former"})
        self.org_b.refresh_from_db()
        self.assertEqual((self.org_b.name, self.org_b.crm.status), ("Beta", "former"))

    def test_the_owner_is_somebody_on_its_staff(self):
        stranger = self.person("sam", "agent", self.gamma)
        for person in (stranger, self.ticket(self.org_b).created_by):
            page = self.post("company_edit", "beta", data=COMPANY | {"account_owner": person.pk})
            self.assertContains(page, "Select a valid choice")

    def test_a_name_is_used_once_and_a_prefix_too(self):
        self.assertContains(self.post("company_create", data=COMPANY | {"name": "beta"}), "already")
        self.assertEqual(ticket_prefix("Beta!"), "BETA")
        self.org_b.ticket_key_prefix = "BETA"
        self.org_b.save()
        self.assertEqual((ticket_prefix("Beta!"), ticket_prefix("3")), ("BETA2", "CO"))

    def test_the_list_counts_open_tickets_and_filters(self):
        self.ticket(self.org_b)
        self.ticket(self.org_b, status="closed")
        [row] = self.get("company_list").context["page"]
        self.assertEqual((row.open_tickets, row.profile.status), (1, "client"))
        for query, found in (
            ({"status": "client"}, True),
            ({"status": "lead"}, False),
            ({"q": "bet"}, True),
            ({"q": "zzz"}, False),
            ({"owner": str(self.agent.pk)}, False),
            ({"owner": "x", "status": "x", "page": "x"}, True),
        ):
            with self.subTest(query=query):
                self.assertEqual(bool(self.get("company_list", **query).context["page"]), found)

    def test_its_page_has_its_own_tickets_at_its_own_address(self):
        ours, theirs = self.ticket(self.org_a), self.ticket(self.org_b)
        page = self.get("company_topic", "beta", "history")
        self.assertEqual([entry["row"] for entry in page.context["page"]], [theirs])
        self.assertContains(page, f"/o/beta/tickets/{theirs.pk}/")
        self.assertEqual(self.client.get(f"/o/beta/tickets/{theirs.pk}/").status_code, 200)
        self.assertNotContains(page, f"tickets/{ours.pk}/")

    def test_a_clients_ticket_names_the_company(self):
        CompanyProfile.objects.create(organization=self.org_b, status="prospect")
        ticket = self.ticket(self.org_b)
        page = self.client.get(f"/o/beta/tickets/{ticket.pk}/")
        self.assertEqual(page.context["crm_company"].status, "prospect")
        self.assertContains(page, "crm/company/beta/")
        self.client.force_login(ticket.created_by)
        customers = self.client.get(reverse("tickets:ticket_detail", args=[ticket.pk]))
        self.assertNotContains(customers, "crm/")


class ContactTests(CrmCase):
    def test_a_new_contact_is_a_customer_who_cannot_sign_in(self):
        person = self.contact(job_title="CTO", phone="555", primary="on")
        self.assertEqual((person.role, person.organization), ("customer", self.org_b))
        self.assertFalse(person.has_usable_password())
        self.assertEqual((person.phone, person.crm_contact.job_title), ("555", "CTO"))
        self.assertContains(self.get("company_detail", "beta"), "Cy Young")
        self.assertEqual(self.get("contact_detail", person.pk).status_code, 200)

    def test_an_address_in_use_is_refused_and_that_account_left_alone(self):
        page = self.post("contact_create", "beta", data=CONTACT | {"email": "ADA@x.com"})
        self.assertContains(page, "another account")
        self.admin_a.refresh_from_db()
        self.assertEqual((self.admin_a.first_name, self.admin_a.role), ("", "admin"))

    def test_an_agent_never_changes_an_address(self):
        person = self.contact()
        self.client.force_login(self.agent)
        changed = CONTACT | {"email": "ann@x.com", "phone": "555"}
        self.assertEqual(self.post("contact_edit", person.pk, data=changed).status_code, 302)
        person.refresh_from_db()
        self.assertEqual((person.email, person.phone), ("cy@acme.example", "555"))

    def test_the_address_is_fixed_once_they_sign_in_with_it(self):
        person = self.contact()
        self.post("contact_edit", person.pk, data=CONTACT | {"email": "new@acme.example"})
        person.refresh_from_db()
        self.assertEqual(person.email, "new@acme.example")
        person.last_login = timezone.now()
        person.save()
        with_password = self.ticket(self.org_b).created_by
        for account in (person, with_password):
            before = account.email
            self.post("contact_edit", account.pk, data=CONTACT | {"email": "evil@x.example"})
            account.refresh_from_db()
            self.assertEqual((account.email, account.first_name), (before, "Cy"))

    def test_a_company_has_one_primary_contact(self):
        first = self.contact(primary="on")
        second = CONTACT | {"email": "b@acme.example", "primary": "on"}
        page = self.post("contact_create", "beta", data=second)
        self.assertContains(page, "Cy Young is the primary contact already")
        self.assertFalse(User.objects.filter(email="b@acme.example").exists())
        # Saving the primary contact again is fine, and another company has its own.
        self.assertEqual(
            self.post("contact_edit", first.pk, data=CONTACT | {"primary": "on"}).status_code, 302
        )
        other = self.ticket(self.gamma).created_by
        ContactProfile(user=other, primary=True).full_clean()

    def test_a_contacts_page_has_only_their_tickets(self):
        mine = self.ticket(self.org_b)
        self.ticket(self.org_b)
        person = self.contact()
        type(mine).objects.filter(pk=mine.pk).update(created_by=person)
        self.assertEqual(list(self.get("contact_detail", person.pk).context["tickets"]), [mine])
