from pathlib import Path

from django.conf import settings
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.models import User


class ShellTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("aria", "aria@x.com", "password123", role="agent")
        self.client = Client(SERVER_NAME="localhost")
        self.client.force_login(self.user)

    def test_agent_page_has_sidebar_controls(self):
        res = self.client.get(reverse("tickets:dashboard"))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertIn('id="sidebar-toggle"', html)
        self.assertIn('id="theme-toggle"', html)
        self.assertIn("js/jackil-ui.js", html)

    def test_customer_page_has_sidebar_controls(self):
        customer = User.objects.create_user("bo", "bo@x.com", "password123", role="customer")
        self.client.force_login(customer)
        res = self.client.get(reverse("tickets:customer_tickets"))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertIn('id="sidebar-toggle"', html)
        self.assertNotIn(">Customer<", html)

    def test_prepaint_script_on_login_page(self):
        res = Client(SERVER_NAME="localhost").get(reverse("accounts:login"))
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        self.assertIn("sqsy-theme", html)
        self.assertIn("jackil-sidebar", html)
        self.assertIn("IBM+Plex+Mono", html)


class StylesheetTokenTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.css = (Path(settings.BASE_DIR) / "static/css/style.css").read_text()
        cls.ui = (Path(settings.BASE_DIR) / "static/js/jackil-ui.js").read_text()
        cls.base = (Path(settings.BASE_DIR) / "templates/base.html").read_text()

    def test_four_themes_present(self):
        self.assertIn(':root[data-theme="light"]', self.css)
        self.assertIn(':root[data-theme="river"]', self.css)
        self.assertIn(':root[data-theme="ink"]', self.css)
        self.assertIn("--brand: var(--coral);", self.css)

    def test_no_hardcoded_sidebar_chrome(self):
        # The Dark theme's --glass token is rgba(28, 28, 33, 0.78) itself, so
        # that literal is only forbidden inside the .sidebar rule.
        start = self.css.index("\n.sidebar {")
        sidebar_rule = self.css[start : self.css.index("}", start)]
        self.assertNotIn("rgba(28, 28, 33, 0.78)", sidebar_rule)
        self.assertIn("var(--glass)", sidebar_rule)
        for literal in (
            "rgba(255,255,255,0.04)",
            "rgba(255,255,255,0.06)",
            "color: var(--bg);",
        ):
            self.assertNotIn(literal, self.css)

    def test_expandable_sidebar_rules(self):
        self.assertIn(':root[data-sidebar="expanded"] .sidebar {', self.css)
        self.assertIn(".sidebar-label { display: none; }", self.css)

    def test_classic_light_theme_tokens(self):
        classic = self.css.split(':root[data-theme="classic"] {')[1].split("}")[0]
        self.assertIn("--bg: #f4f5f7;", classic)
        self.assertIn("--s1: #ffffff;", classic)
        # Text on white needs the deep inks (5.5:1 or better), not Paper's.
        self.assertIn("--rose-ink: #8c4059;", classic)
        self.assertIn("--sky-ink: #285c82;", classic)
        paper = self.css.split(':root[data-theme="light"] {')[1].split("}")[0]
        self.assertIn("--bg: #ede8bb;", paper)

    def test_classic_is_offered_and_system_resolves_to_it(self):
        self.assertIn("const THEMES = ['dark', 'classic', 'light', 'river', 'ink'];", self.ui)
        self.assertIn("classic: 'Light'", self.ui)
        self.assertIn("'classic' : 'dark';", self.ui)
        self.assertIn("? 'classic' : 'dark';", " ".join(self.base.split()))


class ProfileAppearanceTests(TestCase):
    def setUp(self):
        # Session data written by force_login in setUpClass is rolled away with
        # the class-level transaction, so build the user and log in per test.
        self.user = User.objects.create_user(
            "shellagent", "shell@x.com", "password123", role="agent"
        )
        self.client = Client(SERVER_NAME="localhost")
        self.client.force_login(self.user)

    def test_profile_offers_the_light_theme_card(self):
        html = self.client.get(reverse("accounts:profile")).content.decode()
        self.assertIn('data-theme-set="classic"', html)
