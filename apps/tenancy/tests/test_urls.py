"""Addresses that name an organization, and ticket keys per organization (#16)."""

from django.core.exceptions import ValidationError
from django.test import RequestFactory, override_settings
from django.urls import get_script_prefix, reverse

from apps.accounts.models import User
from apps.inbox.ingest import ingest_email
from apps.notifications.models import Notification
from apps.portals.models import Portal
from apps.tenancy.models import OrganizationMembership
from apps.tickets.models import Ticket
from config import settings

from .test_config_scoping import TwoOrganizations, mail


class AddressTests(TwoOrganizations):
    def setUp(self):
        super().setUp()
        self.customer = self.person("cus", "customer", self.org_b)
        self.both = self.person("cy", "admin", self.org_a)
        OrganizationMembership.objects.create(user=self.both, organization=self.org_b)
        self.theirs = self.ticket(self.org_b)
        self.ours = self.ticket(self.org_a)
        Ticket.objects.filter(pk=self.theirs.pk).update(title="Beta ticket")

    def test_the_slug_names_the_organization(self):
        self.client.force_login(self.both)
        self.assertEqual(self.client.get(f"/tickets/{self.theirs.pk}/").status_code, 404)
        page = self.client.get(f"/o/beta/tickets/{self.theirs.pk}/")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.wsgi_request.organization, self.org_b)
        self.assertEqual(self.client.get(f"/o/beta/tickets/{self.ours.pk}/").status_code, 404)
        # The session follows, so pages outside the address stay in it.
        self.assertEqual(self.client.get(f"/tickets/{self.theirs.pk}/").status_code, 200)

    def test_links_on_the_page_stay_under_the_address(self):
        self.client.force_login(self.customer)
        page = self.client.get("/o/beta/my-tickets/")
        self.assertContains(page, 'href="/o/beta/help/"')
        self.assertNotContains(page, "/o/beta/static/")
        self.assertContains(page, "/static/")
        self.assertEqual(get_script_prefix(), "/")
        self.assertEqual(reverse("help:home"), "/help/")
        # Django resolves a relative one once, against whichever address came first.
        self.assertEqual((settings.STATIC_URL, settings.MEDIA_URL), ("/static/", "/media/"))

    def test_someone_elses_organization_is_404_and_lets_them_sign_out(self):
        for person in (self.admin_a, self.ours.created_by):
            self.client.force_login(person)
            page = self.client.get("/o/beta/tickets/")
            self.assertContains(page, "Sign out", status_code=404)
            self.assertNotContains(page, "Beta ticket", status_code=404)
            self.assertEqual(self.client.post("/o/beta/accounts/logout/").status_code, 302)
            self.assertNotIn("_auth_user_id", self.client.session)

    def test_membership_is_not_gained_from_the_address(self):
        self.client.force_login(self.admin_a)
        self.client.get("/o/beta/")
        self.assertNotIn("org_id", self.client.session)
        self.assertEqual(self.client.get(f"/tickets/{self.theirs.pk}/").status_code, 404)

    def test_unknown_slugs_are_404(self):
        self.client.force_login(self.both)
        for path in ("/o/nobody/tickets/", "/o/", "/o//tickets/", "/o/BETA/tickets/"):
            self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_a_missing_slash_is_added_under_the_address(self):
        self.client.force_login(self.customer)
        for path in ("/o/beta/help", "/o/beta/my-tickets"):
            self.assertRedirects(
                self.client.get(path), f"{path}/", 301, fetch_redirect_response=False
            )
        self.assertTrue(self.client.get("/o/beta")["Location"].startswith("/o/beta/"))

    def test_signing_in_happens_at_the_address(self):
        page = self.client.get("/o/beta/tickets/")
        self.assertRedirects(page, "/o/beta/accounts/login/?next=/o/beta/tickets/")
        self.assertEqual(page.wsgi_request.organization, None)

    def test_shared_addresses_are_sent_to_the_only_one_they_have(self):
        for path in ("/admin/login/", "/saml/login/", "/accounts/civil/callback", "/orgs/"):
            page = self.client.get(f"/o/beta{path}?a=1&b=%2F")
            self.assertEqual((page.status_code, page["Location"]), (307, f"{path}?a=1&b=%2F"))
        page = self.client.get("/o/beta/admin/a%23b%3Fc/")
        self.assertEqual(page["Location"], "/admin/a%23b%3Fc/")

    def test_switching_from_an_address_leaves_it(self):
        self.client.force_login(self.both)
        self.client.get("/o/beta/tickets/")
        self.client.post("/orgs/switch/", {"org_id": self.org_a.pk})
        self.assertEqual(self.client.get(f"/tickets/{self.ours.pk}/").status_code, 200)

    @override_settings(ALLOW_REGISTRATION=True)
    def test_registering_at_an_address_joins_that_organization(self):
        form = {
            "username": "new",
            "email": "new@x.com",
            "first_name": "N",
            "last_name": "W",
            "password": "correct horse battery",
            "password_confirm": "correct horse battery",
        }
        self.client.post("/o/beta/accounts/register/", {**form, "organization": self.org_a.pk})
        self.assertEqual(User.objects.get(username="new").organization, self.org_b)

    def test_a_notification_opens_in_the_tickets_organization(self):
        self.client.force_login(self.both)
        note = Notification.objects.create(recipient=self.both, verb="Look", ticket=self.theirs)
        page = self.client.get(f"/notifications/{note.pk}/open/")
        self.assertRedirects(page, f"/o/beta/tickets/{self.theirs.pk}/")
        self.assertRedirects(
            self.client.get(f"/notifications/{note.pk}/open/"), f"/tickets/{self.theirs.pk}/"
        )
        note = Notification.objects.create(recipient=self.both, verb="Look", ticket=self.ours)
        page = self.client.get(f"/o/beta/notifications/{note.pk}/open/")
        self.assertRedirects(page, f"/o/{self.org_a.slug}/tickets/{self.ours.pk}/")

    def test_the_address_does_not_open_a_draft_to_the_wrong_people(self):
        Portal.objects.create(
            organization=self.org_b, name="Beta", slug="beta-desk", is_published=True
        )
        self.client.force_login(self.customer)
        page = self.client.get("/o/beta/portal/beta-desk/")
        self.assertContains(page, "Beta")
        self.client.force_login(self.ours.created_by)
        self.assertEqual(self.client.get("/portal/beta-desk/").status_code, 404)

    def test_the_portal_list_gives_out_the_organizations_address(self):
        Portal.objects.all().delete()
        Portal.objects.create(organization=self.org_a, name="A", slug="desk-a")
        Portal.objects.create(organization=self.org_b, name="B", slug="desk-b")
        url = reverse("console:portal_list")
        self.client.force_login(self.admin_a)
        self.assertContains(self.client.get(url), "http://testserver/portal/desk-a/")
        self.client.force_login(self.admin_b)
        for path in (url, f"/o/beta{url}"):
            self.assertContains(self.client.get(path), "http://testserver/o/beta/portal/desk-b/")


@override_settings(ALLOWED_HOSTS=["testserver", "localhost", "help.beta.com", "help.other.com"])
class CustomDomainTests(TwoOrganizations):
    def setUp(self):
        super().setUp()
        self.org_b.custom_domain = "help.beta.com"
        self.org_b.save()
        self.both = self.person("cy", "admin", self.org_b)
        OrganizationMembership.objects.create(user=self.both, organization=self.org_a)
        self.theirs, self.ours = self.ticket(self.org_b), self.ticket(self.org_a)

    def get(self, path, host):
        return self.client.get(path, headers={"host": host})

    def test_the_domain_names_its_organization_only(self):
        self.client.force_login(self.both)
        for host in ("help.beta.com", "help.beta.com:8000", "HELP.beta.com"):
            page = self.get(f"/tickets/{self.theirs.pk}/", host)
            self.assertEqual(page.status_code, 200, host)
            self.assertEqual(page.wsgi_request.organizations, [self.org_b])
        self.assertEqual(self.get(f"/tickets/{self.ours.pk}/", "help.beta.com").status_code, 404)
        slug = self.org_a.slug
        self.assertEqual(self.get(f"/o/{slug}/tickets/", "help.beta.com").status_code, 404)
        self.assertEqual(self.get("/o/beta/tickets/", "help.beta.com").status_code, 200)

    def test_an_unknown_host_names_no_organization(self):
        page = self.get("/accounts/login/", "help.other.com")
        self.assertIsNone(page.wsgi_request.addressed_organization)
        self.client.force_login(self.admin_a)
        page = self.get("/tickets/", "help.other.com")
        self.assertEqual(page.wsgi_request.organization, self.org_a)
        self.assertEqual(self.get("/tickets/", "evil.example").status_code, 400)

    def test_someone_from_elsewhere_gets_404_at_the_domain(self):
        self.client.force_login(self.admin_a)
        self.assertEqual(self.get("/tickets/", "help.beta.com").status_code, 404)

    def test_the_portal_list_gives_out_the_domain(self):
        Portal.objects.create(organization=self.org_b, name="B", slug="desk-b")
        self.client.force_login(self.admin_b)
        page = self.client.get("/o/beta" + reverse("console:portal_list"))
        self.assertContains(page, "http://help.beta.com/portal/desk-b/")

    def test_a_domain_is_only_a_name(self):
        for bad in ("https://a.com", "a.com/x", "a.com:80", "*.a.com", "localhost", "-a.com"):
            self.org_b.custom_domain = bad
            with self.assertRaises(ValidationError, msg=bad):
                self.org_b.full_clean()
        self.org_b.custom_domain = " Help.Beta.com. "
        self.org_b.full_clean()
        self.assertEqual(self.org_b.custom_domain, "help.beta.com")
        self.org_b.custom_domain = ""
        self.org_b.full_clean()
        self.assertIsNone(self.org_b.custom_domain)

    def test_jackils_own_address_belongs_to_nobody(self):
        from apps.tenancy import middleware

        seen = []
        ask = middleware.OrganizationAddressMiddleware(seen.append)
        type(self.org_b).objects.filter(pk=self.org_b.pk).update(
            custom_domain=middleware.MAIN_DOMAIN
        )
        ask(RequestFactory().get("/", headers={"host": middleware.MAIN_DOMAIN}))
        self.assertIsNone(seen[0].addressed_organization)


class TicketKeyTests(TwoOrganizations):
    def test_each_organization_counts_for_itself(self):
        type(self.org_b).objects.filter(pk=self.org_b.pk).update(
            ticket_key_prefix=self.org_a.ticket_key_prefix
        )
        self.org_b.refresh_from_db()
        first_a, first_b = self.ticket(self.org_a), self.ticket(self.org_b)
        self.assertEqual(first_a.key, first_b.key)
        second = self.ticket(self.org_b)
        self.assertEqual(int(second.key.split("-")[1]), int(first_b.key.split("-")[1]) + 1)

    def test_a_new_prefix_starts_its_own_numbers(self):
        self.assertEqual(self.ticket(self.org_b).key, "BET-1")
        self.org_b.ticket_key_prefix = "NEU"
        self.org_b.save()
        self.assertEqual(self.ticket(self.org_b).key, "NEU-1")

    def test_a_key_in_a_subject_means_the_inboxes_organization(self):
        type(self.org_b).objects.filter(pk=self.org_b.pk).update(
            ticket_key_prefix=self.org_a.ticket_key_prefix
        )
        self.org_b.refresh_from_db()
        ours = self.ticket(self.org_a, requester_email="pat@x.com")
        theirs = self.ticket(self.org_b, requester_email="pat@x.com")
        self.assertEqual(ours.key, theirs.key)
        subject = f"Re: Printer [{ours.key}]"
        for inbox, ticket in ((self.inbox_a, ours), (self.inbox_b, theirs)):
            result = ingest_email(mail("pat@x.com", inbox.email_address, subject), inbox)
            self.assertEqual(result["ticket"], ticket)

    def test_another_organizations_prefix_is_just_text(self):
        ours = self.ticket(self.org_a)
        result = ingest_email(mail("new@x.com", "help@b.com", f"About [{ours.key}]"), self.inbox_b)
        self.assertEqual(result["ticket"].title, f"About [{ours.key}]")

    def test_the_prefix_must_look_like_one(self):
        for bad in ("", "a", "tkt", "A B", "1AB", "A-B", "ABCDEFGHIJK"):
            self.org_b.ticket_key_prefix = bad
            with self.assertRaises(ValidationError, msg=bad):
                self.org_b.full_clean()
