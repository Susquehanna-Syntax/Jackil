"""The enforced CSP (issue #28): one fresh nonce per request, no unsafe-inline scripts."""

import io
import re
import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from apps.accounts.models import User
from apps.wiki.files import SAFE_HEADERS
from apps.wiki.models import Page, Space

_MEDIA = tempfile.mkdtemp()

NONCE_IN_POLICY = re.compile(r"script-src 'self' 'nonce-([^']+)'")


def _png_bytes():
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), "red").save(buffer, format="PNG")
    return buffer.getvalue()


def _nonce(resp) -> str:
    match = NONCE_IN_POLICY.search(resp["Content-Security-Policy"])
    assert match, resp["Content-Security-Policy"]
    return match.group(1)


class CspHeaderTests(TestCase):
    def test_header_present_on_html_page(self):
        resp = self.client.get(reverse("accounts:login"))
        self.assertIn("script-src 'self' 'nonce-", resp["Content-Security-Policy"])

    def test_nonce_changes_per_request(self):
        first = _nonce(self.client.get(reverse("accounts:login")))
        second = _nonce(self.client.get(reverse("accounts:login")))
        self.assertTrue(first)
        self.assertNotEqual(first, second)

    def test_nonce_matches_inline_theme_script(self):
        resp = self.client.get(reverse("accounts:login"))
        self.assertIn(f'<script nonce="{_nonce(resp)}">', resp.content.decode())

    def test_no_unsafe_inline_in_script_src(self):
        policy = self.client.get(reverse("accounts:login"))["Content-Security-Policy"]
        directives = {d.strip().split(" ", 1)[0]: d.strip() for d in policy.split(";")}
        self.assertNotIn("unsafe-inline", directives["script-src"])
        self.assertEqual(directives["style-src"], "style-src 'self' 'unsafe-inline'")

    def test_full_policy_matches_spec(self):
        # Pins every directive, not only script/style, so a dropped or altered
        # one (object-src, base-uri, form-action, frame-ancestors, ...) is caught.
        policy = self.client.get(reverse("accounts:login"))["Content-Security-Policy"]
        nonce = NONCE_IN_POLICY.search(policy).group(1)
        self.assertEqual(
            policy,
            "default-src 'self'; "
            f"script-src 'self' 'nonce-{nonce}'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https:; "
            "font-src 'self' data:; "
            "connect-src 'self'; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            "frame-ancestors 'none'",
        )

    @override_settings(CSP_ENABLED=False)
    def test_disabled_by_setting(self):
        resp = self.client.get(reverse("accounts:login"))
        self.assertNotIn("Content-Security-Policy", resp)


@override_settings(MEDIA_ROOT=_MEDIA)
class CspAttachmentTests(TestCase):
    """The middleware must not overwrite a view's stricter, own policy."""

    @classmethod
    def setUpTestData(cls):
        cls.agent = User.objects.create_user("csp-agent", "ca@x.com", "pw", role="agent")
        space = Space.objects.create(name="CSP")
        cls.page = Page.objects.create(space=space, title="CSP page")

    def setUp(self):
        self.client.force_login(self.agent)

    def test_wiki_attachment_keeps_its_own_policy(self):
        url = reverse("wiki:page_attach", args=[self.page.slug])
        resp = self.client.post(
            url, {"files": SimpleUploadedFile("dot.png", _png_bytes(), "image/png")}
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        resp = self.client.get(resp.json()["files"][0]["url"])
        self.assertEqual(resp["Content-Security-Policy"], SAFE_HEADERS["Content-Security-Policy"])
        self.assertIn("default-src 'none'", resp["Content-Security-Policy"])
