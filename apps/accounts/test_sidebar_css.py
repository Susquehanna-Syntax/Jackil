from django.conf import settings
from django.test import SimpleTestCase


class ExpandedSidebarIsDesktopOnlyTests(SimpleTestCase):
    """The 236px expanded-sidebar overrides once applied at every width.

    They sat after the `@media (max-width: 720px)` block, so on a phone with
    the sidebar expanded in localStorage `.layout` kept a 236px first column:
    the ticket page rendered in a ~220px strip and the bottom bar inherited the
    desktop sidebar's width and group headers, covering the reply form.
    """

    LAYOUT_RULE = ':root[data-sidebar="expanded"] .layout { grid-template-columns: 236px 1fr; }'
    SIDEBAR_RULE = ':root[data-sidebar="expanded"] .sidebar { width: 236px'

    def setUp(self):
        self.css = (settings.BASE_DIR / "static/css/style.css").read_text()

    def enclosing_media(self, needle):
        """The opening line and brace depth of the @media block holding `needle`."""
        at = self.css.index(needle)
        media = self.css.rindex("@media", 0, at)
        body = self.css[media:at]
        return body.splitlines()[0].rstrip("{").strip(), body.count("{") - body.count("}")

    def test_layout_override_is_guarded_by_a_media_rule(self):
        header, depth = self.enclosing_media(self.LAYOUT_RULE)
        self.assertEqual(header, "@media (min-width: 721px)")
        self.assertEqual(depth, 1, "the layout override is not inside the media block")

    def test_desktop_width_sidebar_rule_shares_the_guard(self):
        header, depth = self.enclosing_media(self.SIDEBAR_RULE)
        self.assertEqual(header, "@media (min-width: 721px)")
        self.assertEqual(depth, 1)
