import datetime
import hashlib
import json
import urllib.error
from unittest.mock import patch

from django.core.management import call_command
from django.db import transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.api.models import ApiKey, Webhook, WebhookDelivery
from apps.api.webhooks import deliver, deliver_due
from apps.tickets.events import ticket_status_changed
from apps.tickets.models import Ticket


class ApiKeyAuthTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user("agent", "a@x.com", "p", role="agent")
        self.key = ApiKey.objects.create(name="test", user=self.agent)
        self.customer = User.objects.create_user("cust", "c@x.com", "p", role="customer")
        Ticket.objects.create(
            title="T1", description="d", created_by=self.customer, priority="high"
        )

    def _auth(self, key=None):
        return {"HTTP_AUTHORIZATION": f"Api-Key {key or self.key.raw_key}"}

    def test_list_tickets_with_valid_key(self):
        r = self.client.get("/api/v1/tickets/", **self._auth())
        self.assertEqual(r.status_code, 200)
        self.assertGreaterEqual(r.json()["count"], 1)

    def test_missing_key_is_unauthorized(self):
        r = self.client.get("/api/v1/tickets/")
        self.assertin_status(r.status_code)

    def assertin_status(self, code):
        self.assertIn(code, (401, 403))

    def test_invalid_key_rejected(self):
        r = self.client.get("/api/v1/tickets/", HTTP_AUTHORIZATION="Api-Key bogus")
        self.assertEqual(r.status_code, 401)

    def test_customer_key_forbidden(self):
        ckey = ApiKey.objects.create(name="c", user=self.customer)
        r = self.client.get("/api/v1/tickets/", HTTP_AUTHORIZATION=f"Api-Key {ckey.raw_key}")
        self.assertEqual(r.status_code, 403)

    def test_create_ticket_via_api(self):
        r = self.client.post(
            "/api/v1/tickets/",
            data=json.dumps({"title": "API ticket", "description": "made via api"}),
            content_type="application/json",
            **self._auth(),
        )
        self.assertEqual(r.status_code, 201)
        t = Ticket.objects.get(title="API ticket")
        self.assertEqual(t.source, "api")
        self.assertEqual(t.created_by, self.agent)

    def test_post_message_via_api(self):
        ticket = Ticket.objects.first()
        r = self.client.post(
            f"/api/v1/tickets/{ticket.id}/messages/",
            data=json.dumps({"body": "hello from api", "kind": "reply"}),
            content_type="application/json",
            **self._auth(),
        )
        self.assertEqual(r.status_code, 201)
        self.assertTrue(ticket.messages.filter(body="hello from api").exists())

    def test_key_masked_and_generated(self):
        # After hashing: raw_key is ephemeral, masked shows only the prefix.
        self.assertTrue(self.key.raw_key)
        self.assertIn("…", self.key.masked)
        self.assertNotIn(self.key.raw_key, self.key.masked)


class TicketDeleteTests(TestCase):
    """The API has no ticket delete; tickets keep their history."""

    def setUp(self):
        self.agent = User.objects.create_user("dagent", "da@x.com", "p", role="agent")
        self.admin = User.objects.create_user("dadmin", "dm@x.com", "p", role="admin")
        self.customer = User.objects.create_user("dcust", "dc@x.com", "p", role="customer")
        self.agent_key = ApiKey.objects.create(name="da", user=self.agent)
        self.admin_key = ApiKey.objects.create(name="dm", user=self.admin)
        self.ticket = Ticket.objects.create(
            title="Keep me", description="d", created_by=self.customer, priority="low"
        )

    def _delete(self, key=None, user=None):
        headers = {"HTTP_AUTHORIZATION": f"Api-Key {key.raw_key}"} if key else {}
        if user:
            self.client.force_login(user)
        return self.client.delete(f"/api/v1/tickets/{self.ticket.pk}/", **headers)

    def test_agent_key_delete_is_method_not_allowed(self):
        self.assertEqual(self._delete(key=self.agent_key).status_code, 405)
        self.assertTrue(Ticket.objects.filter(pk=self.ticket.pk).exists())

    def test_admin_key_delete_is_method_not_allowed(self):
        self.assertEqual(self._delete(key=self.admin_key).status_code, 405)
        self.assertTrue(Ticket.objects.filter(pk=self.ticket.pk).exists())

    def test_admin_session_delete_is_method_not_allowed(self):
        r = self._delete(user=self.admin)
        self.assertEqual(r.status_code, 405)
        self.assertTrue(Ticket.objects.filter(pk=self.ticket.pk).exists())
        self.assertEqual(self.client.get(f"/tickets/{self.ticket.pk}/").status_code, 200)

    def test_delete_denial_reports_allowed_methods(self):
        r = self._delete(key=self.agent_key)
        self.assertNotIn("DELETE", r["Allow"].upper().split(", "))
        self.assertIn("GET", r["Allow"].upper().split(", "))

    def test_other_ticket_endpoints_still_work(self):
        r = self.client.patch(
            f"/api/v1/tickets/{self.ticket.pk}/",
            data=json.dumps({"status": "closed"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Api-Key {self.agent_key.raw_key}",
        )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "closed")


class ApiHardeningTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user("hagent", "h@x.com", "p", role="agent")
        self.key = ApiKey.objects.create(name="h", user=self.agent)
        self.customer = User.objects.create_user("hcust", "hc@x.com", "p", role="customer")
        for i in range(5):
            Ticket.objects.create(
                title=f"T{i}", description="d", created_by=self.customer, priority="low"
            )

    def _auth(self):
        return {"HTTP_AUTHORIZATION": f"Api-Key {self.key.raw_key}"}

    def test_page_size_query_param_honored(self):
        r = self.client.get("/api/v1/tickets/?page_size=2", **self._auth())
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["results"]), 2)

    def test_page_size_cap_enforced(self):
        from apps.api.pagination import StandardPagination

        self.assertEqual(StandardPagination.max_page_size, 100)
        self.assertEqual(StandardPagination.page_size_query_param, "page_size")

    def test_throttle_settings_configured(self):
        from django.conf import settings

        self.assertIn("DEFAULT_THROTTLE_RATES", settings.REST_FRAMEWORK)
        self.assertIn("user", settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"])


class WebhookQueueTests(TestCase):
    """Issue #70: deliveries must not run inside the request that made them."""

    def setUp(self):
        self.customer = User.objects.create_user("qcust", "qc@x.com", "p", role="customer")
        self.hook = Webhook.objects.create(
            name="hook", url="https://example.com/hook", event="ticket.created"
        )

    def test_ticket_creation_does_not_post(self):
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            with patch("apps.api.webhooks.urllib.request.urlopen") as mock_open:
                ticket = Ticket.objects.create(
                    title="Slow", description="d", created_by=self.customer
                )
                # Nothing is written, let alone sent, until the change commits.
                self.assertFalse(WebhookDelivery.objects.exists())
        self.assertTrue(callbacks)
        self.assertFalse(mock_open.called)
        delivery = WebhookDelivery.objects.get()
        self.assertEqual(delivery.event, "ticket.created")
        self.assertEqual(delivery.ticket_id, ticket.pk)
        self.assertEqual(delivery.status, "queued")

    def test_rolled_back_ticket_never_queues_a_delivery(self):
        with (
            patch("apps.api.webhooks.urllib.request.urlopen") as mock_open,
            self.captureOnCommitCallbacks(execute=True) as callbacks,
        ):
            with transaction.atomic():
                Ticket.objects.create(title="Doomed", description="d", created_by=self.customer)
                transaction.set_rollback(True)
        self.assertEqual(callbacks, [])
        self.assertFalse(mock_open.called)
        self.assertFalse(WebhookDelivery.objects.exists())

    def test_status_change_does_not_post(self):
        Webhook.objects.create(name="upd", url="https://example.com/upd", event="ticket.updated")
        ticket = Ticket.objects.create(title="Move", description="d", created_by=self.customer)
        with (
            patch("apps.api.webhooks.urllib.request.urlopen") as mock_open,
            self.captureOnCommitCallbacks(execute=True),
        ):
            ticket_status_changed.send(sender=Ticket, ticket=ticket, actor=None, new_status="open")
        self.assertFalse(mock_open.called)
        self.assertTrue(WebhookDelivery.objects.filter(event="ticket.updated").exists())

    def test_each_status_change_sends_the_status_it_made(self):
        """The payload is frozen at commit, so a later change cannot rewrite an
        earlier event that is still waiting to be sent."""
        Webhook.objects.create(name="upd", url="https://example.com/upd", event="ticket.updated")
        with self.captureOnCommitCallbacks(execute=True):
            ticket = Ticket.objects.create(title="Twice", description="d", created_by=self.customer)
        for status in ("in_progress", "closed"):
            ticket.status = status
            ticket.save()
            with self.captureOnCommitCallbacks(execute=True):
                ticket_status_changed.send(
                    sender=Ticket, ticket=ticket, actor=None, new_status=status
                )
        with patch("apps.api.webhooks.urllib.request.urlopen") as mock_open:
            mock_open.return_value.__enter__.return_value.status = 200
            deliver_due()
        sent = [json.loads(c.args[0].data) for c in mock_open.call_args_list]
        updates = [p["ticket"]["status"] for p in sent if p["event"] == "ticket.updated"]
        self.assertEqual(updates, ["in_progress", "closed"])

    def test_a_queued_event_is_still_sent_after_the_ticket_is_deleted(self):
        with self.captureOnCommitCallbacks(execute=True):
            ticket = Ticket.objects.create(title="Gone", description="d", created_by=self.customer)
        pk = ticket.pk
        ticket.delete()
        with patch("apps.api.webhooks.urllib.request.urlopen") as mock_open:
            mock_open.return_value.__enter__.return_value.status = 200
            self.assertEqual(deliver_due(), (1, 0))
        self.assertEqual(json.loads(mock_open.call_args.args[0].data)["ticket"]["id"], pk)

    def test_payload_carries_the_ticket_fields_subscribers_read(self):
        with self.captureOnCommitCallbacks(execute=True):
            ticket = Ticket.objects.create(
                title="Payload", description="d", created_by=self.customer, source="api"
            )
        delivery = WebhookDelivery.objects.get()
        with patch("apps.api.webhooks.urllib.request.urlopen") as mock_open:
            mock_open.return_value.__enter__.return_value.status = 200
            deliver(delivery)
        sent = json.loads(mock_open.call_args.args[0].data)["ticket"]
        self.assertEqual(
            sorted(sent),
            ["created_at", "id", "priority", "requester_email", "source", "status", "title"],
        )
        self.assertEqual(sent["id"], ticket.pk)
        self.assertEqual(sent["source"], "api")

    def test_worker_sends_a_queued_delivery(self):
        with self.captureOnCommitCallbacks(execute=True):
            Ticket.objects.create(title="Queued", description="d", created_by=self.customer)
        with patch("apps.api.webhooks.urllib.request.urlopen") as mock_open:
            mock_open.return_value.__enter__.return_value.status = 204
            delivered, failed = deliver_due()
        self.assertEqual((delivered, failed), (1, 0))
        delivery = WebhookDelivery.objects.get()
        self.assertEqual(delivery.status, "sent")
        self.assertIsNotNone(delivery.sent_at)
        self.hook.refresh_from_db()
        self.assertEqual(self.hook.last_status, "204")

    def test_failed_delivery_is_retried_with_a_backoff(self):
        with self.captureOnCommitCallbacks(execute=True):
            Ticket.objects.create(title="Retry", description="d", created_by=self.customer)
        with patch("apps.api.webhooks.urllib.request.urlopen") as mock_open:
            mock_open.side_effect = urllib.error.URLError("timed out")
            deliver_due()
        delivery = WebhookDelivery.objects.get()
        self.assertEqual((delivery.status, delivery.attempts), ("retry", 1))
        self.assertGreater(delivery.next_attempt_at, timezone.now())
        self.hook.refresh_from_db()
        self.assertTrue(self.hook.last_status.startswith("error:"))

    def test_delivery_is_dropped_once_attempts_run_out(self):
        with self.captureOnCommitCallbacks(execute=True):
            Ticket.objects.create(title="Deaf", description="d", created_by=self.customer)
        delivery = WebhookDelivery.objects.get()
        delivery.attempts = delivery.max_attempts - 1
        delivery.save(update_fields=["attempts"])
        with patch("apps.api.webhooks.urllib.request.urlopen") as mock_open:
            mock_open.side_effect = urllib.error.HTTPError(
                "https://example.com/hook", 500, "boom", None, None
            )
            deliver_due()
        self.assertTrue(mock_open.called)
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, delivery.attempts), ("failed", 5))
        self.hook.refresh_from_db()
        self.assertEqual(self.hook.last_status, "http 500")
        with patch("apps.api.webhooks.urllib.request.urlopen") as mock_open:
            # A dropped delivery is never retried again.
            delivery.next_attempt_at = timezone.now() - datetime.timedelta(minutes=5)
            delivery.save(update_fields=["next_attempt_at"])
            delivered, failed = deliver_due()
        self.assertEqual((delivered, failed), (0, 0))
        self.assertFalse(mock_open.called)

    def test_a_live_claim_by_another_worker_is_left_alone(self):
        with self.captureOnCommitCallbacks(execute=True):
            Ticket.objects.create(title="Taken", description="d", created_by=self.customer)
        delivery = WebhookDelivery.objects.get()
        rival = WebhookDelivery.objects.get(pk=delivery.pk)
        self.assertTrue(delivery.claim())
        self.assertFalse(rival.claim())
        with patch("apps.api.webhooks.urllib.request.urlopen") as mock_open:
            delivered, failed = deliver_due()
        self.assertEqual((delivered, failed), (0, 0))
        self.assertFalse(mock_open.called)

    def test_a_delivery_left_by_a_dead_worker_is_picked_up(self):
        with self.captureOnCommitCallbacks(execute=True):
            Ticket.objects.create(title="Orphan", description="d", created_by=self.customer)
        delivery = WebhookDelivery.objects.get()
        delivery.claim()
        # A worker that died mid-attempt leaves ``sending`` behind: the claim is
        # counted as an attempt and put back in the queue, so a payload that
        # kills workers cannot strand the delivery in a loop.
        WebhookDelivery.reclaim_abandoned(timezone.now() + datetime.timedelta(seconds=700))
        with patch("apps.api.webhooks.urllib.request.urlopen") as mock_open:
            self.assertEqual(deliver_due(), (0, 0))
            self.assertFalse(mock_open.called)
        delivery.refresh_from_db()
        self.assertEqual((delivery.status, delivery.attempts), ("retry", 1))
        self.assertIn("worker", delivery.last_error)

    def test_a_fresh_claim_is_not_reclaimed(self):
        with self.captureOnCommitCallbacks(execute=True):
            Ticket.objects.create(title="Busy", description="d", created_by=self.customer)
        WebhookDelivery.objects.get().claim()
        self.assertEqual(WebhookDelivery.reclaim_abandoned(), 0)
        self.assertEqual(WebhookDelivery.objects.get().status, "sending")

    def test_a_run_stops_starting_attempts_once_its_budget_is_spent(self):
        Webhook.objects.create(name="two", url="https://example.com/two", event="ticket.created")
        with self.captureOnCommitCallbacks(execute=True):
            Ticket.objects.create(title="Slow", description="d", created_by=self.customer)
        clock = iter([0.0, 0.0, 31.0])
        with (
            patch("apps.api.webhooks.time.monotonic", side_effect=lambda: next(clock)),
            patch("apps.api.webhooks.urllib.request.urlopen") as mock_open,
        ):
            mock_open.return_value.__enter__.return_value.status = 200
            self.assertEqual(deliver_due(budget=30), (1, 0))
        self.assertEqual(WebhookDelivery.objects.filter(status="queued").count(), 1)

    def test_worker_command_drains_the_queue(self):
        with self.captureOnCommitCallbacks(execute=True):
            Ticket.objects.create(title="Cmd", description="d", created_by=self.customer)
        with patch("apps.api.webhooks.urllib.request.urlopen") as mock_open:
            mock_open.return_value.__enter__.return_value.status = 200
            call_command("deliver_webhooks")
        self.assertTrue(mock_open.called)
        self.assertEqual(WebhookDelivery.objects.get().status, "sent")


def _back_to_latest():
    """Every app at its latest migration again: going back to an older api
    migration also unapplied whatever came after it."""
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


class ApiKeyHashingTests(TransactionTestCase):
    # TransactionTestCase, not TestCase: the migration test below runs a
    # MigrationExecutor, and SQLite schema edits cannot happen inside a
    # TestCase transaction. All other tests in this class are plain asserts.

    def setUp(self):
        self.agent = User.objects.create_user("hashagent", "ha@x.com", "p", role="agent")
        self.admin = User.objects.create_user("hashadmin", "hd@x.com", "p", role="admin")

    def test_raw_key_is_not_stored(self):
        key = ApiKey.objects.create(name="k", user=self.agent)
        self.assertNotIn("key", {f.name for f in ApiKey._meta.get_fields()})
        row = ApiKey.objects.get(pk=key.pk)
        self.assertEqual(row.key_hash, ApiKey.hash_key(key.raw_key))
        self.assertNotIn(key.raw_key, row.key_hash)

    def test_valid_key_authenticates_by_hash(self):
        key = ApiKey.objects.create(name="k", user=self.agent)
        r = self.client.get("/api/v1/tickets/", HTTP_AUTHORIZATION=f"Api-Key {key.raw_key}")
        self.assertEqual(r.status_code, 200)

    def test_stored_hash_cannot_be_used_as_key(self):
        key = ApiKey.objects.create(name="k", user=self.agent)
        r = self.client.get("/api/v1/tickets/", HTTP_AUTHORIZATION=f"Api-Key {key.key_hash}")
        self.assertEqual(r.status_code, 401)

    def test_inactive_key_rejected(self):
        key = ApiKey.objects.create(name="k", user=self.agent)
        key.is_active = False
        key.save()
        r = self.client.get("/api/v1/tickets/", HTTP_AUTHORIZATION=f"Api-Key {key.raw_key}")
        self.assertEqual(r.status_code, 401)

    def test_masked_shows_prefix_only(self):
        key = ApiKey.objects.create(name="k", user=self.agent)
        self.assertEqual(key.masked, f"{key.prefix}…")
        self.assertNotIn(key.raw_key, key.masked)
        self.assertNotIn(key.key_hash, key.masked)

    def test_new_keys_have_jk_prefix(self):
        key = ApiKey.objects.create(name="k", user=self.agent)
        self.assertTrue(key.raw_key.startswith("jk_"))
        self.assertEqual(key.prefix, key.raw_key[:8])

    def test_key_shown_once(self):
        self.client.force_login(self.admin)
        self.client.post(reverse("console:key_create"), {"name": "reveal"})
        raw = self.client.session["new_api_key"]
        key = ApiKey.objects.get(name="reveal")
        first = self.client.get(reverse("console:api_home")).content.decode()
        self.assertIn(raw, first)
        second = self.client.get(reverse("console:api_home")).content.decode()
        self.assertNotIn(raw, second)
        self.assertNotIn(key.key_hash, second)
        self.assertIn(key.prefix, second)

    def test_migration_hashes_existing_key(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor
        from django.utils import timezone

        # Rewind to the hash-fields state so the legacy raw-key column exists,
        # insert an old-style row, then replay the hashing and removal steps.
        # A fresh MigrationExecutor per direction: its loader caches applied
        # migrations and would otherwise compute the plan from a stale state.
        ApiKey.objects.all().delete()
        raw = "legacy-token-1234"
        try:
            MigrationExecutor(connection).migrate([("api", "0003_apikey_hash_fields")])
            with connection.cursor() as c:
                c.execute(
                    "INSERT INTO api_apikey"
                    " (name, key, user_id, is_active, created_at, prefix, key_hash)"
                    " VALUES (%s, %s, %s, %s, %s, %s, NULL)",
                    ("legacy", raw, self.agent.pk, True, timezone.now(), ""),
                )
            MigrationExecutor(connection).migrate([("api", "0005_remove_apikey_key")])
        finally:
            _back_to_latest()
        row = ApiKey.objects.get(name="legacy")
        self.assertEqual(row.key_hash, "sha256$" + hashlib.sha256(raw.encode()).hexdigest())
        self.assertEqual(row.prefix, raw[:8])
        # The pre-migration raw key still authenticates afterwards.
        r = self.client.get("/api/v1/tickets/", HTTP_AUTHORIZATION=f"Api-Key {raw}")
        self.assertEqual(r.status_code, 200)

    def test_migration_hashes_several_existing_keys(self):
        from django.db import IntegrityError, connection
        from django.db.migrations.executor import MigrationExecutor
        from django.utils import timezone

        # More than one old-style row: every raw value is cleared during the
        # hashing step, so the replay must tolerate several emptied rows.
        ApiKey.objects.all().delete()
        raws = [f"legacy-token-{n}" for n in range(3)]
        try:
            MigrationExecutor(connection).migrate([("api", "0003_apikey_hash_fields")])
            with connection.cursor() as c:
                c.executemany(
                    "INSERT INTO api_apikey"
                    " (name, key, user_id, is_active, created_at, prefix, key_hash)"
                    " VALUES (%s, %s, %s, %s, %s, %s, NULL)",
                    [
                        (f"legacy-{n}", raw, self.agent.pk, True, timezone.now(), "")
                        for n, raw in enumerate(raws)
                    ],
                )
            try:
                MigrationExecutor(connection).migrate([("api", "0005_remove_apikey_key")])
            except IntegrityError as exc:
                self.fail(f"replay over existing rows raised {exc!r}")
        finally:
            _back_to_latest()
        for n, raw in enumerate(raws):
            row = ApiKey.objects.get(name=f"legacy-{n}")
            self.assertEqual(row.key_hash, "sha256$" + hashlib.sha256(raw.encode()).hexdigest())
            self.assertEqual(row.prefix, raw[:8])
            r = self.client.get("/api/v1/tickets/", HTTP_AUTHORIZATION=f"Api-Key {raw}")
            self.assertEqual(r.status_code, 200)
