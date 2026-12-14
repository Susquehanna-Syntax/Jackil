from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.automation.engine import apply_actions, rule_matches, run_rules
from apps.automation.models import AutomationFiring, AutomationRule
from apps.tickets.models import Ticket, TicketMessage
from apps.tickets.services import change_status_and_priority


class RuleMatchTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", "u@x.com", "p")
        self.ticket = Ticket.objects.create(
            title="VPN is down", description="urgent", created_by=self.user, priority="high"
        )

    def test_eq_condition_matches(self):
        rule = AutomationRule(conditions=[{"field": "priority", "op": "eq", "value": "high"}])
        self.assertTrue(rule_matches(rule, self.ticket))

    def test_eq_condition_no_match(self):
        rule = AutomationRule(conditions=[{"field": "priority", "op": "eq", "value": "low"}])
        self.assertFalse(rule_matches(rule, self.ticket))

    def test_contains_condition(self):
        rule = AutomationRule(conditions=[{"field": "title", "op": "contains", "value": "vpn"}])
        self.assertTrue(rule_matches(rule, self.ticket))

    def test_empty_conditions_always_match(self):
        self.assertTrue(rule_matches(AutomationRule(conditions=[]), self.ticket))

    def test_all_conditions_required(self):
        rule = AutomationRule(
            conditions=[
                {"field": "priority", "op": "eq", "value": "high"},
                {"field": "status", "op": "eq", "value": "closed"},
            ]
        )
        self.assertFalse(rule_matches(rule, self.ticket))


class ApplyActionsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", "u@x.com", "p")
        self.agent = User.objects.create_user("a", "a@x.com", "p", role="agent")
        self.ticket = Ticket.objects.create(
            title="T", description="d", created_by=self.user, priority="low", tags=""
        )

    def test_set_priority_and_tag(self):
        rule = AutomationRule(
            actions=[
                {"type": "set_priority", "value": "critical"},
                {"type": "add_tag", "value": "escalated"},
            ]
        )
        applied = apply_actions(rule, self.ticket)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.priority, "critical")
        self.assertIn("escalated", self.ticket.tags)
        self.assertEqual(set(applied), {"set_priority", "add_tag"})

    def test_assign_action(self):
        rule = AutomationRule(actions=[{"type": "assign", "value": self.agent.pk}])
        apply_actions(rule, self.ticket)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.assigned_to, self.agent)

    def test_add_note_records_system_event(self):
        rule = AutomationRule(actions=[{"type": "add_note", "value": "auto note"}])
        apply_actions(rule, self.ticket)
        self.assertTrue(TicketMessage.objects.filter(ticket=self.ticket, kind="system").exists())

    def test_invalid_action_ignored(self):
        rule = AutomationRule(actions=[{"type": "nonsense", "value": "x"}, "notadict"])
        self.assertEqual(apply_actions(rule, self.ticket), [])


class RunRulesTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", "u@x.com", "p")

    def test_on_create_rule_runs_via_signal(self):
        AutomationRule.objects.create(
            name="Escalate VPN",
            trigger="on_create",
            conditions=[{"field": "title", "op": "contains", "value": "vpn"}],
            actions=[{"type": "set_priority", "value": "critical"}],
        )
        ticket = Ticket.objects.create(
            title="VPN outage", description="d", created_by=self.user, priority="low"
        )
        ticket.refresh_from_db()
        self.assertEqual(ticket.priority, "critical")

    def test_run_rules_increments_run_count(self):
        rule = AutomationRule.objects.create(
            name="R", trigger="on_reply", actions=[{"type": "add_tag", "value": "x"}]
        )
        ticket = Ticket.objects.create(title="T", description="d", created_by=self.user)
        run_rules(ticket, "on_reply")
        rule.refresh_from_db()
        self.assertEqual(rule.run_count, 1)


class TimerRuleTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", "u@x.com", "p")

    def _ticket_in_status(self, status, hours_in_status):
        ticket = Ticket.objects.create(
            title="T", description="d", created_by=self.user, status=status
        )
        # update() bypasses auto_now so the backdated timestamp survives.
        Ticket.objects.filter(pk=ticket.pk).update(
            status_changed_at=timezone.now() - timedelta(hours=hours_in_status)
        )
        ticket.refresh_from_db()
        return ticket

    def _auto_close_rule(self, status, threshold=24):
        return AutomationRule.objects.create(
            name=f"Close stale {status}",
            trigger="on_timer",
            conditions=[
                {"field": "status", "op": "eq", "value": status},
                {"field": "hours_in_status", "op": "gte", "value": threshold},
            ],
            actions=[{"type": "set_status", "value": "closed"}],
        )

    def _notes(self, ticket):
        return TicketMessage.objects.filter(ticket=ticket, kind="system")

    def test_resolved_ticket_closed_after_threshold(self):
        self._auto_close_rule("resolved")
        stale = self._ticket_in_status("resolved", 25)
        fresh = self._ticket_in_status("resolved", 1)
        call_command("run_automation_timers")
        stale.refresh_from_db()
        fresh.refresh_from_db()
        self.assertEqual(stale.status, "closed")
        self.assertEqual(fresh.status, "resolved")

    def test_pending_ticket_auto_closed_after_threshold(self):
        self._auto_close_rule("pending")
        ticket = self._ticket_in_status("pending", 25)
        call_command("run_automation_timers")
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "closed")

    def test_one_shot_rule_fires_once(self):
        AutomationRule.objects.create(
            name="Note stale resolved",
            trigger="on_timer",
            conditions=[{"field": "status", "op": "eq", "value": "resolved"}],
            actions=[{"type": "add_note", "value": "stale"}],
        )
        ticket = self._ticket_in_status("resolved", 30)
        call_command("run_automation_timers")
        call_command("run_automation_timers")
        self.assertEqual(self._notes(ticket).count(), 1)
        self.assertEqual(AutomationFiring.objects.filter(ticket=ticket).count(), 1)

    def test_repeat_rule_fires_again_after_interval(self):
        rule = AutomationRule.objects.create(
            name="Pending reminder",
            trigger="on_timer",
            repeat=True,
            repeat_every_hours=4,
            conditions=[{"field": "status", "op": "eq", "value": "pending"}],
            actions=[{"type": "add_note", "value": "still pending"}],
        )
        ticket = self._ticket_in_status("pending", 10)
        call_command("run_automation_timers")
        call_command("run_automation_timers")  # interval has not elapsed yet
        self.assertEqual(self._notes(ticket).count(), 1)
        AutomationFiring.objects.filter(rule=rule, ticket=ticket).update(
            fired_at=timezone.now() - timedelta(hours=5)
        )
        call_command("run_automation_timers")
        self.assertEqual(self._notes(ticket).count(), 2)

    def test_status_change_sets_status_changed_at(self):
        ticket = Ticket.objects.create(title="T", description="d", created_by=self.user)
        # A new ticket's clock starts at creation.
        self.assertIsNotNone(ticket.status_changed_at)
        change_status_and_priority(ticket, self.user, status="resolved")
        ticket.refresh_from_db()
        self.assertIsNotNone(ticket.status_changed_at)
        Ticket.objects.filter(pk=ticket.pk).update(
            status_changed_at=timezone.now() - timedelta(hours=10)
        )
        change_status_and_priority(ticket, self.user, status="open")
        ticket.refresh_from_db()
        self.assertGreater(ticket.status_changed_at, timezone.now() - timedelta(minutes=5))


class TimerRuleReviewTests(TimerRuleTests):
    """Defects found reviewing 51.1."""

    def test_unassigned_alert_fires_on_a_new_ticket(self):
        AutomationRule.objects.create(
            name="Unassigned",
            trigger="on_timer",
            conditions=[
                {"field": "assigned", "op": "eq", "value": "false"},
                {"field": "hours_in_status", "op": "gte", "value": 0},
            ],
            actions=[{"type": "add_note", "value": "nobody has this"}],
        )
        ticket = Ticket.objects.create(title="New", description="d", created_by=self.user)
        call_command("run_automation_timers")
        self.assertEqual(self._notes(ticket).count(), 1)

    def test_a_status_change_outside_the_service_restarts_the_clock(self):
        ticket = self._ticket_in_status("pending", 100)
        ticket.status = "open"  # e.g. a customer's email reply reopening it
        ticket.save(update_fields=["status"])
        ticket.refresh_from_db()
        self.assertGreater(ticket.status_changed_at, timezone.now() - timedelta(minutes=5))

    def test_saving_other_fields_keeps_the_clock(self):
        ticket = self._ticket_in_status("pending", 100)
        before = ticket.status_changed_at
        ticket.title = "Renamed"
        ticket.save()
        ticket.refresh_from_db()
        self.assertEqual(ticket.status_changed_at, before)

    def test_repeat_without_an_interval_fires_once(self):
        AutomationRule.objects.create(
            name="No interval",
            trigger="on_timer",
            repeat=True,
            repeat_every_hours=None,
            conditions=[{"field": "status", "op": "eq", "value": "pending"}],
            actions=[{"type": "add_note", "value": "ping"}],
        )
        ticket = self._ticket_in_status("pending", 10)
        call_command("run_automation_timers")
        call_command("run_automation_timers")
        self.assertEqual(self._notes(ticket).count(), 1)

    def test_run_count_counts_every_firing(self):
        rule = AutomationRule.objects.create(
            name="Count",
            trigger="on_timer",
            conditions=[{"field": "status", "op": "eq", "value": "pending"}],
            actions=[{"type": "add_note", "value": "n"}],
        )
        for _ in range(3):
            self._ticket_in_status("pending", 10)
        call_command("run_automation_timers")
        rule.refresh_from_db()
        self.assertEqual(rule.run_count, 3)
