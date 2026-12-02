from html.parser import HTMLParser
from pathlib import Path

from django.conf import settings
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.models import User


class SidebarLinks(HTMLParser):
    """Collects the anchors inside the sidebar <nav>, with their text."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self._in_nav = False
        self._anchor = None

    def handle_starttag(self, tag, attrs):
        if tag == "nav":
            self._in_nav = True
        elif tag == "a" and self._in_nav:
            self._anchor = {"attrs": dict(attrs), "names": []}
        elif tag == "img" and self._anchor is not None:
            self._anchor["names"].append(dict(attrs).get("alt") or "")

    def handle_endtag(self, tag):
        if tag == "a" and self._anchor is not None:
            self.links.append(self._anchor)
            self._anchor = None
        elif tag == "nav":
            self._in_nav = False

    def handle_data(self, data):
        if self._anchor is not None:
            self._anchor["names"].append(data)


def sidebar_links(html):
    parser = SidebarLinks()
    parser.feed(html)
    parser.close()
    return parser.links


def accessible_name(link):
    """The name a browser computes for a link: aria-label, else its rendered
    text. An <svg> contributes no text, so an icon-only link with no
    aria-label has an empty name."""
    label = link["attrs"].get("aria-label")
    if label:
        return label.strip()
    return "".join(link["names"]).strip()


def _by_href(html):
    return {link["attrs"]["href"]: link for link in sidebar_links(html) if "href" in link["attrs"]}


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

    def test_profile_link_has_an_accessible_name(self):
        # Issue #74: the avatar link shows initials or a blank-alt image, so
        # without aria-label Chrome computes an empty name.
        html = self.client.get(reverse("tickets:dashboard")).content.decode()
        profile = _by_href(html)[reverse("accounts:profile")]
        self.assertEqual(profile["attrs"].get("data-tip"), "Your profile")
        self.assertEqual(accessible_name(profile), "Your profile")

    def test_settings_and_logout_links_have_accessible_names(self):
        # Issue #74: these two links hold only an SVG, so data-tip alone is
        # not part of the accessible name.
        admin = User.objects.create_user("root", "root@x.com", "password123", role="admin")
        self.client.force_login(admin)
        html = self.client.get(reverse("tickets:dashboard")).content.decode()
        links = _by_href(html)
        for href, tip in (
            (reverse("console:settings_home"), "Settings"),
            (reverse("accounts:logout"), "Log out"),
        ):
            self.assertEqual(links[href]["attrs"].get("data-tip"), tip, href)
            self.assertEqual(accessible_name(links[href]), tip, href)

    def test_nav_icons_are_labelled_when_the_sidebar_is_expanded(self):
        # The collapsed icon-only links get their names from data-tip at
        # runtime (static/js/jackil-ui.js), so every one of them has to carry it.
        html = self.client.get(reverse("tickets:dashboard")).content.decode()
        icons = [
            link["attrs"]
            for link in sidebar_links(html)
            if "sidebar-icon" in link["attrs"].get("class", "")
        ]
        self.assertGreater(len(icons), 5)
        self.assertFalse([attrs for attrs in icons if not attrs.get("data-tip")])
        js = Path("static/js/jackil-ui.js").read_text()
        self.assertIn(".sidebar-icon[data-tip]", js)
        self.assertIn("sidebar-label", js)

    def test_nav_links_come_from_the_sidebar_nav(self):
        # Guards the parser helpers above: without a <nav> around the sidebar
        # there are no links to check, so an empty list would pass vacuously.
        links = sidebar_links('<div class="sidebar"><a href="/x/">X</a></div>')
        self.assertEqual(links, [])
        links = sidebar_links('<nav class="sidebar"><a href="/x/">X</a><a href="/y/"></a></nav>')
        self.assertEqual([link["attrs"]["href"] for link in links], ["/x/", "/y/"])
        self.assertEqual(accessible_name(links[0]), "X")
        self.assertEqual(accessible_name(links[1]), "")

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
