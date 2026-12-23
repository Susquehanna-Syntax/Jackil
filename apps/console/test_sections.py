"""The sections of an area, in the sidebar and as tabs (templatetags/sections.py)."""

import re

from django.urls import reverse

from apps.projects.models import Project
from apps.tenancy.tests.test_config_scoping import TwoOrganizations


class SectionTests(TwoOrganizations):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin_a)

    def listed(self, page, area):
        """The words under *area* in the sidebar, and whether they show."""
        html = page.content.decode()
        found = re.search(rf'id="sb-subs-{area}"([^>]*)>(.*?)</div>', html, re.S)
        if not found:
            return None
        return re.findall(r">([^<>]+)</a>", found[2]), "hidden" not in found[1]

    def test_an_area_lists_its_pages_and_opens_where_you_are(self):
        page = self.client.get(reverse("reports:reports_home"))
        self.assertEqual(
            self.listed(page, "reports"), (["Saved reports", "Client reports", "Time report"], True)
        )
        self.assertEqual(self.listed(page, "wiki"), (["Home", "All pages", "Templates"], False))
        # The same ones are tabs on the page, with this one marked in both places.
        self.assertContains(page, 'aria-current="page">Saved reports', count=2)

    def test_what_would_refuse_is_left_out(self):
        self.client.force_login(self.person("ann", "agent", self.org_a))
        page = self.client.get(reverse("wiki:home"))
        self.assertEqual(self.listed(page, "wiki")[0], ["Home", "All pages"])
        self.assertIsNone(self.listed(page, "items"))
        for area in ("tickets", "wiki", "reports"):
            html = page.content.decode()
            part = re.search(rf'id="sb-subs-{area}".*?</div>', html, re.S)
            for url in re.findall(r'href="([^"]+)"', part[0] if part else ""):
                with self.subTest(url=url):
                    self.assertEqual(self.client.get(url).status_code, 200)

    def test_customers_have_none(self):
        self.client.force_login(self.ticket(self.org_a).created_by)
        page = self.client.get(reverse("tickets:customer_tickets"))
        self.assertNotContains(page, "sb-subs")

    def test_inside_a_project_its_own_pages_are_listed(self):
        project = Project.objects.create(organization=self.org_a, key="NET", name="Network")
        page = self.client.get(reverse("projects:board", args=[project.key]))
        names = ["All projects", "Board", "Reports", "Settings"]
        self.assertEqual(self.listed(page, "projects"), (names, True))
