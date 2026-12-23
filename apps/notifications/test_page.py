"""The notifications page: its two lists, the search, and doing several at once."""

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.notifications.models import Notification
from apps.tenancy.models import Organization
from apps.tickets.models import Ticket

LIST = "/notifications/"


class NotificationsPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.me = User.objects.create_user("me", "me@x.com", "pw", role="agent")
        cls.other = User.objects.create_user("other", "o@x.com", "pw", role="agent")
        cls.ticket = Ticket.objects.create(title="Printer on fire", created_by=cls.other)
        Notification.objects.all().delete()
        cls.new = cls.note("answered your ticket", ticket=cls.ticket, actor=cls.other)
        cls.old = cls.note("closed the project", is_read=True)

    @classmethod
    def note(cls, verb, recipient=None, **fields):
        return Notification.objects.create(recipient=recipient or cls.me, verb=verb, **fields)

    def setUp(self):
        self.client.force_login(self.me)

    def bulk(self, action, *notes, query=""):
        body = {"action": action, "ids": [note.pk for note in notes], "query": query}
        return self.client.post(reverse("notifications:bulk"), body)

    def test_unread_ones_first_and_everything_under_all(self):
        page = self.client.get(LIST)
        self.assertContains(page, "answered your ticket")
        self.assertNotContains(page, "closed the project")
        self.assertContains(self.client.get(LIST, {"show": "all"}), "closed the project")

    def test_the_search_looks_at_the_ticket_and_the_person_too(self):
        for words in ("answered", "printer", "other"):
            self.assertContains(self.client.get(LIST, {"search": words}), "answered your ticket")
        self.assertContains(self.client.get(LIST, {"search": "nope"}), "No notifications match")

    def test_the_live_filter_gets_only_the_list(self):
        part = self.client.get(LIST, {"partial": "1"})
        self.assertContains(part, "data-live-results")
        self.assertNotContains(part, "<html")

    def test_older_ones_are_on_the_next_page(self):
        for number in range(60):
            self.note(f"note {number}.")
        self.assertNotContains(self.client.get(LIST), "note 0.")
        self.assertContains(self.client.get(LIST, {"page": 2}), "note 0.")

    def test_several_are_marked_or_deleted_together(self):
        answer = self.bulk("read", self.new, query="show=all")
        self.assertRedirects(answer, f"{LIST}?show=all")
        self.assertFalse(self.me.notifications.filter(is_read=False).exists())
        self.bulk("unread", self.new, self.old)
        self.assertEqual(self.me.notifications.filter(is_read=False).count(), 2)
        self.bulk("delete", self.old)
        self.assertEqual(list(self.me.notifications.all()), [self.new])

    def test_never_somebody_elses_or_of_an_organization_i_am_not_in(self):
        theirs = self.note("for the other", recipient=self.other)
        away = Organization.objects.create(name="Away", slug="away")
        gone = self.note("of an old job", organization=away)
        for action in ("read", "delete"):
            self.bulk(action, theirs, gone)
        self.client.post(reverse("notifications:read_all"))
        for note in (theirs, gone):
            note.refresh_from_db()
            self.assertFalse(note.is_read)

    def test_made_up_ids_and_actions_do_nothing(self):
        body = {"action": "explode", "ids": ["x", "-1", "9" * 40, self.new.pk]}
        self.assertEqual(self.client.post(reverse("notifications:bulk"), body).status_code, 302)
        self.assertEqual(self.client.get(reverse("notifications:bulk")).status_code, 405)
        self.assertEqual(self.me.notifications.count(), 2)
