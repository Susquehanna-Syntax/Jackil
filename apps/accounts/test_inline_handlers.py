import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

HANDLER = re.compile(r"""(?<![\w-])on[a-z]+\s*=\s*(?:"|')""")
SCRIPT_OPEN = re.compile(r"<script\b[^>]*>", re.I)
# A JSON block is data: browsers never run it, so the policy does not block it.
DATA_BLOCK = 'type="application/json"'

THEME_FILE = Path("templates/base.html")


def html_templates():
    roots = [settings.BASE_DIR / "templates"]
    roots += sorted((settings.BASE_DIR / "apps").glob("*/templates"))
    for root in roots:
        yield from sorted(root.rglob("*.html"))


class NoInlineHandlersTests(SimpleTestCase):
    """The Content-Security-Policy (config/csp.py) blocks inline handlers and
    scripts, and fonts and styles from other sites. Handlers live in static/js/
    and read their question from `data-confirm`; the theme block in base.html
    has to run before first paint and carries the nonce."""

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
                if "src=" in m.group(0) or DATA_BLOCK in m.group(0):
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

    def test_no_script_style_or_font_from_another_site(self):
        remote = re.compile(r"<(?:script|link)\b[^>]*(?:src|href)=[\"'](?:https?:)?//", re.I)
        for path in html_templates():
            self.assertIsNone(remote.search(path.read_text()), path)
        for path in sorted((settings.BASE_DIR / "static" / "css").glob("*.css")):
            self.assertNotRegex(path.read_text(), r"(?:@import|url\()\s*[\"']?(?:https?:)?//", path)
