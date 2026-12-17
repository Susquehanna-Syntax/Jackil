import re
from pathlib import Path

from django.conf import settings
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.portals.models import Portal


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


class CsrfTokenTagTests(TestCase):
    """``getCsrf()`` (static/js/jackil-ui.js) read only the csrftoken cookie,
    which Django writes only in a response that asked for a token.
    A fetch call never carries one, so an admin whose first page of the session
    is the Help center — after SAML or Civil sign-in, or after cookies are
    cleared — sends an empty ``X-CSRFToken`` and Save comes back 403. base.html's
    meta tag hands out the token on such a response."""

    TOKEN_TAG = re.compile(r'<meta name="csrf-token" content="([a-zA-Z0-9]{64})"')
    GET_CSRF = re.compile(r"function getCsrf\(\) \{.*?\n\}", re.S)

    def setUp(self):
        self.admin = User.objects.create_user("csrf-admin", "ca@x.com", "password123", role="admin")
        self.slug = Portal.objects.get(is_default=True).slug

    def test_the_pin_save_page_carries_a_token_to_a_cookieless_browser(self):
        """A browser holding only a session cookie — the issue's repro — gets a
        token from the Help center's page itself."""
        self.client.force_login(self.admin)
        bearer = Client(SERVER_NAME="localhost")
        bearer.cookies["sessionid"] = self.client.cookies["sessionid"]

        resp = bearer.get(reverse("portals:portal", args=[self.slug]))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("/pins/", resp.content.decode())
        self.assertIsNotNone(
            self.TOKEN_TAG.search(resp.content.decode()), "the page carries no token"
        )

    def test_another_fetch_only_page_carries_a_token_too(self):
        """``/wiki/<slug>/`` has no form of its own; the preview POST inside it
        is a fetch too."""
        from apps.wiki.models import Page, Space

        space = Space.objects.create(name="Csrf tests")
        page = Page.objects.create(space=space, title="A page", body="no forms here")
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("wiki:page_detail", args=[page.slug]))
        self.assertEqual(resp.status_code, 200)
        self.assertIsNotNone(
            self.TOKEN_TAG.search(resp.content.decode()), "the page carries no token"
        )

    def test_the_page_also_leaves_a_cookie_for_later_requests(self):
        """Rendering the tag asks Django for a token, so the same response sets
        the csrftoken cookie and later pages can read it as before."""
        self.client.force_login(self.admin)
        bearer = Client(SERVER_NAME="localhost")
        bearer.cookies["sessionid"] = self.client.cookies["sessionid"]
        resp = bearer.get(reverse("portals:portal", args=[self.slug]))
        self.assertIsNotNone(self.TOKEN_TAG.search(resp.content.decode()))
        self.assertIn(settings.CSRF_COOKIE_NAME, resp.cookies)

    def test_get_csrf_falls_back_to_the_meta_tag(self):
        """The JS half: with no cookie to read, getCsrf() takes the token from
        base.html's meta tag instead of returning an empty header."""
        js = (Path(settings.BASE_DIR) / "static/js/jackil-ui.js").read_text()
        match = self.GET_CSRF.search(js)
        self.assertIsNotNone(match, "getCsrf() is no longer the function this covers")
        body = match.group(0)
        self.assertIn("document.cookie", body, "the cookie is no longer read first")
        self.assertIn('meta[name="csrf-token"]', body)

    def test_the_save_is_refused_with_no_token_then_accepted_with_the_page_s(self):
        """Nothing to send gets 403; the token on the page is what turns that
        into a saved order."""
        self.client.force_login(self.admin)
        bearer = Client(SERVER_NAME="localhost", enforce_csrf_checks=True)
        bearer.cookies["sessionid"] = self.client.cookies["sessionid"]
        pins = reverse("portals:portal_pins", args=[self.slug])

        refused = bearer.post(
            pins, data='{"forms": [], "spaces": []}', content_type="application/json"
        )
        self.assertEqual(refused.status_code, 403)

        page = bearer.get(reverse("portals:portal", args=[self.slug]))
        match = self.TOKEN_TAG.search(page.content.decode())
        self.assertIsNotNone(match, "the page carries no token")
        accepted = bearer.post(
            pins,
            data='{"forms": [], "spaces": []}',
            content_type="application/json",
            headers={"x-csrftoken": match.group(1)},
        )
        self.assertEqual(accepted.status_code, 200)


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
