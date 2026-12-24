import json
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.api.models import Webhook, WebhookDelivery
from apps.sla.service import check_and_flag_breaches, escalate
from apps.tickets.models import Ticket
from apps.tickets.services import change_status_and_priority, post_message


class WebhookEventTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user("agent", "a@x.com", "p", role="agent")
        self.customer = User.objects.create_user("cust", "c@x.com", "p", role="customer")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.customer)

    def hook(self, *events):
        return Webhook.objects.create(name="H", url="https://x.example", events=list(events))

    def sent(self, act):
        """The payloads that *act* queues, by event."""
        with self.captureOnCommitCallbacks(execute=True):
            act()
        return {row.event: json.loads(row.payload) for row in WebhookDelivery.objects.all()}

    def change(self, **values):
        return lambda: change_status_and_priority(self.ticket, self.agent, **values)

    def test_reply_fires_ticket_replied(self):
        self.hook("ticket.replied")
        sent = self.sent(lambda: post_message(self.ticket, self.customer, "Still broken"))
        payload = sent["ticket.replied"]
        self.assertEqual(payload["event"], "ticket.replied")
        self.assertEqual(payload["ticket"]["key"], self.ticket.display_key)
        self.assertEqual(payload["message"]["author"], "cust")
        self.assertNotIn("Still broken", json.dumps(payload))

    def test_a_note_fires_nothing(self):
        self.hook("*")
        note = self.sent(lambda: post_message(self.ticket, self.agent, "Hm", kind="note"))
        self.assertEqual(note, {})

    def test_priority_change_fires_event(self):
        self.hook("ticket.priority_changed")
        sent = self.sent(self.change(priority="high", status="pending"))
        self.assertEqual(list(sent), ["ticket.priority_changed"])
        change = sent["ticket.priority_changed"]["change"]
        self.assertEqual(change, {"from": "medium", "to": "high"})

    def test_status_change_fires_status_changed_and_legacy_updated(self):
        self.hook("ticket.status_changed", "ticket.updated")
        sent = self.sent(self.change(status="pending"))
        self.assertEqual(set(sent), {"ticket.status_changed", "ticket.updated"})
        self.assertEqual(sent["ticket.status_changed"]["change"], {"from": "open", "to": "pending"})

    def test_wildcard_webhook_receives_all_events(self):
        self.hook("*")
        sent = self.sent(self.change(status="pending", priority="low"))
        # Without the old name for the first of them.
        self.assertEqual(set(sent), {"ticket.status_changed", "ticket.priority_changed"})

    def test_sla_breach_fires_sla_breached(self):
        self.hook("sla.breached")
        Ticket.objects.update(resolution_due=timezone.now() - timedelta(hours=1))
        self.ticket.refresh_from_db()
        sent = self.sent(lambda: escalate(self.ticket, check_and_flag_breaches(self.ticket)))
        self.assertEqual(sent["sla.breached"]["targets"], ["resolution"])
        self.assertEqual(sent["sla.breached"]["ticket"]["priority"], "high")

    @patch("apps.licensing.service.has_feature", new=lambda slug: True)
    def test_rating_fires_ticket_rated(self):
        self.hook("ticket.rated")
        Ticket.objects.update(status="resolved")
        self.client.force_login(self.customer)
        url = reverse("tickets:ticket_rate", args=[self.ticket.pk])
        sent = self.sent(lambda: self.client.post(url, {"score": 4, "comment": "Quick"}))
        self.assertEqual(sent["ticket.rated"]["rating"], {"score": 4, "comment": "Quick"})


class WebhookFormTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user("boss", "b@x.com", "p", role="admin"))

    def save(self, *events):
        data = {"name": "N", "url": "https://x.example", "events": events, "is_active": "on"}
        return self.client.post(reverse("console:webhook_create"), data)

    def test_events_are_chosen_together(self):
        self.save("ticket.replied", "ticket.rated")
        hook = Webhook.objects.get()
        self.assertEqual(hook.events, ["ticket.replied", "ticket.rated"])
        page = self.client.get(reverse("console:webhook_edit", args=[hook.pk]))
        self.assertContains(page, "checked", count=3)
        self.assertContains(self.client.get(reverse("console:api_home")), "Ticket rated")

    def test_every_event_stands_alone(self):
        self.save("*", "ticket.rated")
        self.assertEqual(Webhook.objects.get().events, ["*"])

    def test_one_is_needed_and_must_exist(self):
        for events in ((), ("ticket.eaten",)):
            self.assertEqual(self.save(*events).status_code, 200)
        self.assertFalse(Webhook.objects.exists())


class WebhookMigrationTests(TransactionTestCase):
    def test_existing_single_event_webhook_migrated_to_list(self):
        def columns():
            with connection.cursor() as cursor:
                cursor.execute("SELECT name, event FROM api_webhook ORDER BY name")
                return cursor.fetchall()

        for name, events in (("a", ["ticket.updated"]), ("b", ["*"]), ("c", ["sla.breached"])):
            Webhook.objects.create(name=name, url="https://x.example", events=events)
        try:
            call_command("migrate", "api", "0009", verbosity=0)
            old = [("a", "ticket.updated"), ("b", "ticket.created"), ("c", "ticket.updated")]
            self.assertEqual([tuple(row) for row in columns()], old)
        finally:
            call_command("migrate", verbosity=0)
        self.assertEqual(Webhook.objects.get(name="a").events, ["ticket.updated"])
        self.assertEqual(Webhook.objects.get(name="b").events, ["ticket.created"])
