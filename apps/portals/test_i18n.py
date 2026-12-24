"""Issue #58: portal templates and reply emails are marked for translation.

The markup must be present, and the English output must be exactly what it was
before any markup was added.
"""

from pathlib import Path

from django.conf import global_settings, settings
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.portals.models import Portal
from apps.wiki.models import Page, Space

MARKED_TEMPLATES = [
    "base.html",
    "search.html",
    "_helpcenter.html",
    "_aside.html",
    "settings.html",
    "edit.html",
]
APP_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = APP_DIR / "templates" / "portals"


class TranslationMarkupTests(TestCase):
    def test_portal_templates_load_i18n_and_mark_text(self):
        for name in MARKED_TEMPLATES:
            text = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
            self.assertRegex(text, r"\{% load [^%]*\bi18n\b[^%]*%\}", msg=name)
            marked = "{% translate " in text or "{% blocktranslate" in text
            self.assertTrue(marked, msg=name)


class PortalEnglishUnchangedTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user("i18n-cust", "c@x.com", "pw", role="customer")
        self.portal = Portal.objects.create(
            name="Service desk", slug="service-desk", is_published=True
        )
        self.grounds = Space.objects.create(name="Grounds")
        self.page = Page.objects.create(
            space=self.grounds,
            title="Report a hole",
            body="Asphalt.",
            is_published_to_help_center=True,
        )
        self.client.force_login(self.customer)

    def test_home_renders_the_same_english_text(self):
        page = self.client.get(reverse("portals:portal", args=[self.portal.slug]))
        self.assertEqual(page.status_code, 200)
        for expected in (
            "How can we <em>help?</em>",
            "Search our guides, or ask us directly.",
            "Open a ticket",
            "Browse help",
            "Powered by Jackil",
            "You have no open requests.",
            "Still stuck?",
            'placeholder="Describe the problem, e.g. the Wi-Fi keeps dropping"',
            "Report a hole",
        ):
            self.assertContains(page, expected)

    def test_search_renders_the_same_english_text(self):
        page = self.client.get(
            reverse("portals:portal_search", args=[self.portal.slug]), {"q": "hole"}
        )
        self.assertContains(page, "1 result for “hole”")
        self.assertContains(page, "Search Service desk…")
        self.assertContains(page, "Grounds")

    def test_search_empty_state_uses_the_same_english_plural_and_copy(self):
        page = self.client.get(
            reverse("portals:portal_search", args=[self.portal.slug]), {"q": "zzz"}
        )
        self.assertContains(page, "0 results for “zzz”")
        self.assertContains(page, "No results")
        self.assertContains(page, "Try a different search, or")
        self.assertContains(page, "open a ticket")


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class NoTranslationConfigTests(TestCase):
    def test_language_settings_are_untouched(self):
        self.assertEqual(settings.LANGUAGE_CODE, "en-us")
        self.assertTrue(settings.USE_I18N)
        self.assertEqual(settings.LANGUAGES, global_settings.LANGUAGES)
        self.assertEqual(settings.LOCALE_PATHS, global_settings.LOCALE_PATHS)
        self.assertNotIn("django.middleware.locale.LocaleMiddleware", settings.MIDDLEWARE)

    def test_no_translation_files_exist(self):
        root = APP_DIR.parents[1]
        for folder in ("apps", "config", "templates"):
            for pattern in ("*.po", "*.mo"):
                found = [str(p.relative_to(root)) for p in (root / folder).rglob(pattern)]
                self.assertEqual(found, [], msg=f"{folder}/{pattern}")
