"""Ticket tags: the upgrade from text, and everything that reads or writes them."""

import json

from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.http import QueryDict
from django.test import TestCase, TransactionTestCase

from apps.accounts.models import User
from apps.api.models import ApiKey
from apps.automation.engine import rule_matches
from apps.automation.models import AutomationRule
from apps.tenancy.models import Organization
from apps.tickets.filters import filter_tickets
from apps.tickets.models import Tag, Ticket, tag_names


class TagUpgradeTests(TransactionTestCase):
    BEFORE = [("tickets", "0019_ticket_status_changed_at")]
    FILLED = [("tickets", "0021_backfill_tags")]

    def setUp(self):
        # TransactionTestCase flushes seeded rows between tests.
        Organization.default()

    def migrate(self, targets=None):
        executor = MigrationExecutor(connection)
        executor.migrate(targets or executor.loader.graph.leaf_nodes())
        return MigrationExecutor(connection).loader.project_state(targets).apps if targets else None

    def test_text_becomes_tags_and_back(self):
        self.addCleanup(self.migrate)
        old = self.migrate(self.BEFORE).get_model("tickets", "Ticket")
        organization = old._meta.get_field("organization").related_model.objects.first()
        texts = {"many": "VPN, network ,, vpn", "same": "Network", "long": "x" * 400, "none": ""}
        for title, text in texts.items():
            old.objects.create(
                title=title, tags=text, key=f"OLD-{title}", organization=organization
            )

        new = self.migrate(self.FILLED)
        found = {
            t.title: sorted(t.labels.values_list("name", flat=True))
            for t in new.get_model("tickets", "Ticket").objects.all()
        }
        self.assertEqual(
            found,
            {"many": ["network", "vpn"], "same": ["network"], "long": ["x" * 255], "none": []},
        )
        self.assertEqual(new.get_model("tickets", "Tag").objects.count(), 3)

        self.migrate()
        self.assertEqual(Ticket.objects.get(title="many").tag_text, "network, vpn")

        old = self.migrate(self.BEFORE).get_model("tickets", "Ticket")
        self.assertEqual(old.objects.get(title="many").tags, "network, vpn")


class TagTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user("agent", "a@x.com", "p", role="agent")
        self.client.force_login(self.agent)

    def ticket(self, title="T", tags=""):
        ticket = Ticket.objects.create(title=title, description="D", created_by=self.agent)
        ticket.tags.set(Tag.from_text(tags))
        return ticket

    def rule(self, trigger, tags):
        return AutomationRule.objects.create(
            name="r",
            trigger=trigger,
            conditions=[{"field": "tags", "op": "contains", "value": tags}],
            actions=[{"type": "set_priority", "value": "critical"}],
        )

    def test_names_are_split_trimmed_and_lowercase(self):
        self.assertEqual(tag_names(" VPN, a b ,,vpn"), ["vpn", "a b"])
        self.assertEqual(tag_names(None), [])

    def test_one_tag_however_it_is_written(self):
        tag = Tag.objects.create(name="VPN")
        self.assertEqual(Tag.from_text("vpn"), [tag])
        with transaction.atomic(), self.assertRaises(IntegrityError):
            Tag.objects.create(name="vPn")

    def test_a_ticket_with_two_matching_tags_is_found_once(self):
        ticket = self.ticket(tags="vpn-office, vpn-home")
        self.ticket("Other", tags="hardware")
        found = filter_tickets(Ticket.objects.all(), QueryDict("search=VPN"), self.agent)
        self.assertEqual(list(found), [ticket])
        self.assertEqual(found.count(), 1)

    def test_a_rule_compares_tags_whatever_their_order(self):
        ticket = self.ticket(tags="vpn, access")
        for op, value, expected in [
            ("eq", "VPN,access", True),
            ("eq", "vpn", False),
            ("ne", "vpn", True),
            ("contains", "vpn, acc", True),
            ("contains", "printer", False),
        ]:
            with self.subTest(op=op, value=value):
                conditions = [{"field": "tags", "op": op, "value": value}]
                self.assertIs(rule_matches(AutomationRule(conditions=conditions), ticket), expected)

    def test_rules_see_the_tags_a_new_or_edited_ticket_was_saved_with(self):
        self.rule("on_create", "urgent")
        self.rule("on_status_change", "billing")
        page = {"title": "N", "description": "D", "tags": "Urgent"}
        self.client.post("/tickets/create/", page)
        made = Ticket.objects.get(title="N")
        self.assertEqual((made.tag_text, made.priority), ("urgent", "critical"))

        page |= {"tags": "Billing", "status": "pending", "priority": "low"}
        self.client.post(f"/tickets/{made.pk}/edit/", page)
        made.refresh_from_db()
        self.assertEqual((made.tag_text, made.priority), ("billing", "critical"))

    def test_the_api_keeps_one_comma_separated_string(self):
        self.rule("on_create", "vpn")
        key = ApiKey.objects.create(name="k", user=self.agent)
        send = {
            "content_type": "application/json",
            "HTTP_AUTHORIZATION": f"Api-Key {key.raw_key}",
        }
        body = json.dumps({"title": "A", "description": "D", "tags": "VPN, network"})
        made = self.client.post("/api/v1/tickets/", body, **send)
        self.assertEqual(made.status_code, 201, made.content)
        self.assertEqual(made.json()["tags"], "network, vpn")
        self.assertEqual(Ticket.objects.get(title="A").priority, "critical")

        url = f"/api/v1/tickets/{made.json()['id']}/"
        kept = self.client.patch(url, json.dumps({"title": "B"}), **send)
        self.assertEqual(kept.json()["tags"], "network, vpn")
        cleared = self.client.patch(url, json.dumps({"tags": ""}), **send)
        self.assertEqual(cleared.json()["tags"], "")
