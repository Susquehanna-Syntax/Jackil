import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

HANDLER = re.compile(r"""(?<![\w-])on[a-z]+\s*=\s*(?:"|')""")
SCRIPT_OPEN = re.compile(r"<script\b[^>]*>", re.I)

THEME_FILE = Path("templates/base.html")


def html_templates():
    roots = [settings.BASE_DIR / "templates"]
    roots += sorted((settings.BASE_DIR / "apps").glob("*/templates"))
    for root in roots:
        yield from sorted(root.rglob("*.html"))


class NoInlineHandlersTests(SimpleTestCase):
    """Issue #28 phase 1: a CSP without 'unsafe-inline' is coming in 28.2.

    An inline `on*=` attribute or a `<script>` block without `src` would be
    blocked by that header, so neither may survive in a template. Handlers
    live in the page's file under static/js/ and read their prompt from
    `data-confirm`; the sole exception is the theme block in base.html's
    <head>, which has to run before first paint.
    """

    def test_no_inline_event_handler_attributes(self):
        for path in html_templates():
            text = path.read_text()
            for m in HANDLER.finditer(text):
                rel = path.relative_to(settings.BASE_DIR)
                line = text[: m.start()].count("\n") + 1
                self.fail(f"{rel}:{line} still has the inline handler {m.group(0)!r}")

    def test_no_inline_script_outside_the_theme_block(self):
        for path in html_templates():
            rel = path.relative_to(settings.BASE_DIR)
            if rel == THEME_FILE:
                continue
            text = path.read_text()
            for m in SCRIPT_OPEN.finditer(text):
                if "src=" in m.group(0):
                    continue
                line = text[: m.start()].count("\n") + 1
                self.fail(f"{rel}:{line} has an inline <script>; move it into static/js/")

    def test_theme_block_is_the_only_inline_script_in_base(self):
        text = (settings.BASE_DIR / THEME_FILE).read_text()
        inline = [m for m in SCRIPT_OPEN.finditer(text) if "src=" not in m.group(0)]
        self.assertEqual(len(inline), 1, "base.html must keep exactly one inline script")
        end = text.find("</script>", inline[0].end())
        self.assertNotEqual(end, -1, "the theme block is never closed")
        block = text[inline[0].end() : end]
        self.assertIn("before first paint", block)
        self.assertIn("sqsy-theme", block)
