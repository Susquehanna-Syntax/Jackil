"""Issue #58: agent ticket templates and the dashboard are marked for translation.

The markup must be present and load i18n after any extends tag, and the
English output of the ticket pages must keep its known headings.
"""

import re
from pathlib import Path

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.tickets.models import Ticket

ROOT_DIR = Path(__file__).resolve().parents[3]
MARKED_TEMPLATES = [
    "tickets/activity.html",
    "tickets/assign.html",
    "tickets/create.html",
    "tickets/customer_tickets.html",
    "tickets/dashboard_public.html",
    "tickets/detail.html",
    "tickets/edit.html",
    "tickets/list.html",
    "tickets/_results.html",
    "tickets/search.html",
    "dashboards/dashboard.html",
]


def _read(name):
    return (ROOT_DIR / "templates" / name).read_text(encoding="utf-8")


class TranslationMarkupTests(TestCase):
    def test_templates_load_i18n_and_mark_text(self):
        for name in MARKED_TEMPLATES:
            text = _read(name)
            self.assertRegex(text, r"\{% load [^%]*\bi18n\b[^%]*%\}", msg=name)
            marked = "{% translate " in text or "{% blocktranslate" in text
            self.assertTrue(marked, msg=name)

    def test_load_i18n_comes_after_extends(self):
        for name in MARKED_TEMPLATES:
            text = _read(name)
            match = re.search(r"\{% load [^%]*\bi18n\b[^%]*%\}", text)
            self.assertIsNotNone(match, msg=name)
            extends = re.search(r"\{% extends ", text)
            if extends is not None:
                self.assertLess(extends.start(), match.start(), msg=name)


class EnglishOutputTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.ticket = Ticket.objects.create(
            title="Printer", description="Jams", created_by=self.customer
        )

    def test_ticket_list_renders_english_headings(self):
        self.client.force_login(self.agent)
        response = self.client.get(reverse("tickets:ticket_list"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "All Tickets")
        self.assertContains(response, "Printer")

    def test_ticket_detail_renders_english_headings(self):
        self.client.force_login(self.agent)
        response = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Conversation (0)")
        self.assertContains(response, "Manage Ticket")
        self.assertContains(response, "Send Reply")
