"""A public help center: what somebody without an account gets to see of it."""

from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.customfields.models import RequestForm
from apps.portals.models import Portal
from apps.tenancy.models import Organization
from apps.tickets.models import Ticket
from apps.wiki.models import Page, Space


class VisitorTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.shown, cls.hidden = (Space.objects.create(name=name) for name in ("Wi-Fi", "Payroll"))
        cls.guide = cls.page(cls.shown, "Join the Wi-Fi", published=True)
        cls.internal = cls.page(cls.shown, "Wi-Fi controller login", published=False)
        cls.elsewhere = cls.page(cls.hidden, "Wi-Fi for payroll", published=True)
        cls.portal = Portal.objects.create(
            name="Front desk", slug="front-desk", is_published=True, is_public=True
        )
        cls.portal.spaces.set([cls.shown])
        cls.customer = User.objects.create_user("cus", "c@x.com", "pw", role="customer")
        cls.agent = User.objects.create_user("zebediah", "a@x.com", "pw", role="agent")

    @staticmethod
    def page(space, title, *, published):
        return Page.objects.create(
            space=space,
            title=title,
            body=f"{title}, step 1.",
            is_published_to_help_center=published,
        )

    def setUp(self):
        cache.clear()

    def get(self, name, *args, **query):
        return self.client.get(reverse(f"portals:{name}", args=["front-desk", *args]), query)

    def test_a_visitor_reads_the_guides_it_shows_and_no_others(self):
        home = self.get("portal")
        self.assertContains(home, "Join the Wi-Fi")
        self.assertContains(home, "/portal/front-desk/a/join-the-wi-fi/")
        self.assertEqual(home["X-Robots-Tag"], "noindex, nofollow")
        self.assertContains(self.get("portal_article", self.guide.slug), "step 1.")
        for page in (self.internal, self.elsewhere):
            self.assertEqual(self.get("portal_article", page.slug).status_code, 404)

    def test_the_search_finds_only_those_guides(self):
        found = self.get("portal_search", q="wi-fi")
        self.assertContains(found, "Join the Wi-Fi")
        self.assertNotContains(found, "controller")
        self.assertNotContains(found, "payroll")
        titles = [
            guide["title"] for guide in self.get("portal_suggest", q="wi-fi").json()["guides"]
        ]
        self.assertEqual(titles, ["Join the Wi-Fi"])
        section = self.get("portal_search", space=self.shown.pk)
        self.assertContains(section, "Join the Wi-Fi")
        self.assertEqual(self.get("portal_search", space=self.hidden.pk).status_code, 404)

    def test_only_its_own_forms_are_named(self):
        RequestForm.objects.create(name="New laptop", slug="new-laptop")
        RequestForm.objects.create(name="New salary", slug="new-salary")
        self.portal.request_forms = ["new-laptop"]
        self.portal.save()
        self.assertContains(self.get("portal"), "New laptop")
        self.assertNotContains(self.get("portal"), "New salary")
        forms = [form["name"] for form in self.get("portal_suggest", q="new").json()["forms"]]
        self.assertEqual(forms, ["New laptop"])

    def test_it_tells_nothing_about_people_or_their_tickets(self):
        self.guide.author = self.agent
        self.guide.save()
        Ticket.objects.create(title="Broken door", created_by=self.customer)
        for answer in (self.get("portal"), self.get("portal_article", self.guide.slug)):
            self.assertNotContains(answer, "Broken door")
            self.assertNotContains(answer, "zebediah")  # who wrote it
            self.assertNotContains(answer, "sb-group")  # the sidebar
        self.assertNotContains(self.get("portal"), "Arrange this page")

    def test_the_rest_still_asks_for_a_sign_in(self):
        for url in (
            reverse("tickets:ticket_create"),
            reverse("help:home"),
            reverse("help:article", args=[self.guide.slug]),
        ):
            answer = self.client.get(url)
            self.assertEqual(answer.status_code, 302, url)
            self.assertIn("login", answer.url)
        self.assertNotEqual(
            self.client.post(reverse("portals:portal_pins", args=["front-desk"])).status_code, 200
        )

    def test_one_that_is_not_public_looks_like_none_at_all(self):
        there = self.client.get("/portal/no-such-one/")
        for change in ({"is_public": False}, {"is_public": True, "is_published": False}):
            Portal.objects.filter(pk=self.portal.pk).update(**change)
            for name, args in (
                ("portal", ()),
                ("portal_search", ()),
                ("portal_article", [self.guide.slug]),
            ):
                answer = self.get(name, *args)
                self.assertEqual(answer.status_code, there.status_code)
                self.assertIn("login", answer.url)

    def test_somebody_signed_in_elsewhere_is_a_visitor_and_stays_signed_in(self):
        other = Organization.objects.create(name="Bakery", slug="bakery")
        baker = User.objects.create_user("bak", "b@x.com", "pw", role="admin", organization=other)
        self.client.force_login(baker)
        answer = self.get("portal")
        self.assertContains(answer, "Join the Wi-Fi")
        self.assertNotContains(answer, "Arrange this page")
        self.assertEqual(self.client.get(reverse("tickets:ticket_list")).status_code, 200)
        Portal.objects.filter(pk=self.portal.pk).update(is_public=False)
        self.assertEqual(self.get("portal").status_code, 404)

    def test_another_organizations_address_does_not_show_it(self):
        Organization.objects.create(name="Bakery", slug="bakery")
        self.assertEqual(self.client.get("/o/bakery/portal/front-desk/").status_code, 302)

    def test_there_is_a_limit_for_an_address(self):
        with patch("apps.portals.public.VISITS_PER_MINUTE", 2):
            codes = [self.get("portal").status_code for _ in range(3)]
        self.assertEqual(codes, [200, 200, 429])

    def test_a_picture_shows_when_a_public_guide_has_it(self):
        from django.core.files.base import ContentFile

        from apps.wiki.models import PageAttachment

        def attached(page):
            made = PageAttachment.objects.create(page=page, original_name="a.txt", size=1)
            made.file.save("a.txt", ContentFile(b"x"))
            url = reverse("wiki:attachment_download", args=[made.pk])
            page.body = f"[a.txt]({url})"
            page.save()
            return url

        self.assertEqual(self.client.get(attached(self.guide)).status_code, 200)
        for page in (self.internal, self.elsewhere):
            self.assertEqual(self.client.get(attached(page)).status_code, 302)
