from unittest import mock

from django.db.models import F
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.automation import engine
from apps.automation.engine import apply_actions, rule_matches, run_rules
from apps.automation.models import AutomationRule
from apps.notifications.models import Notification
from apps.tickets.models import Ticket, TicketMessage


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

    def test_department_by_name(self):
        from apps.accounts.models import Department

        self.ticket.department = Department.objects.create(name="IT")
        rule = AutomationRule(conditions=[{"field": "department", "op": "contains", "value": "it"}])
        self.assertTrue(rule_matches(rule, self.ticket))


class UnassignedTicketTests(TestCase):
    """A rule author reaches for ``assigned_to`` (the UI's "Unassigned" state is
    an empty assignee), and the condition must read it as a name rather than
    crash or compare against ``None``."""

    def setUp(self):
        self.user = User.objects.create_user("u", "u@x.com", "p")
        self.agent = User.objects.create_user("agent2", "a2@x.com", "p", role="agent")
        self.ticket = Ticket.objects.create(title="T", description="d", created_by=self.user)

    def test_unassigned_ticket_matches_the_empty_value(self):
        rule = AutomationRule(conditions=[{"field": "assigned_to", "op": "eq", "value": ""}])
        self.assertTrue(rule_matches(rule, self.ticket))

    def test_assigned_ticket_matches_its_assignee_name(self):
        self.ticket.assigned_to = self.agent
        rule = AutomationRule(
            conditions=[{"field": "assigned_to", "op": "contains", "value": "agent2"}]
        )
        self.assertTrue(rule_matches(rule, self.ticket))

    def test_assigned_ticket_is_not_unassigned(self):
        self.ticket.assigned_to = self.agent
        rule = AutomationRule(conditions=[{"field": "assigned_to", "op": "eq", "value": ""}])
        self.assertFalse(rule_matches(rule, self.ticket))


class ApplyActionTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", "u@x.com", "p")
        self.agent = User.objects.create_user("agent", "a@x.com", "p", role="agent")
        self.ticket = Ticket.objects.create(
            title="T", description="D", created_by=self.user, priority="low"
        )

    def test_set_priority(self):
        rule = AutomationRule(actions=[{"type": "set_priority", "value": "critical"}])
        apply_actions(rule, self.ticket)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.priority, "critical")

    def test_multiple_actions(self):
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

    def test_add_note_records_system_event(self):
        rule = AutomationRule(actions=[{"type": "add_note", "value": "auto note"}])
        apply_actions(rule, self.ticket)
        self.assertTrue(TicketMessage.objects.filter(ticket=self.ticket, kind="system").exists())

    def test_invalid_action_ignored(self):
        rule = AutomationRule(actions=[{"type": "nonsense", "value": "x"}, "notadict"])
        self.assertEqual(apply_actions(rule, self.ticket), [])


class SetStatusActionTests(TestCase):
    """``set_status`` must change a status the way every other path does."""

    def setUp(self):
        self.user = User.objects.create_user("u", "u@x.com", "p")
        self.ticket = Ticket.objects.create(
            title="T", description="D", created_by=self.user, priority="low"
        )

    def _rule(self, status):
        return AutomationRule(actions=[{"type": "set_status", "value": status}])

    def test_an_unknown_status_is_not_applied(self):
        self.assertEqual(apply_actions(self._rule("archived"), self.ticket), [])
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "open")

    def test_closing_stamps_closed_at(self):
        apply_actions(self._rule("closed"), self.ticket)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "closed")
        self.assertIsNotNone(self.ticket.closed_at)

    def test_reopening_clears_closed_at(self):
        self.ticket.status = "resolved"
        self.ticket.closed_at = timezone.now()
        self.ticket.save()
        apply_actions(self._rule("open"), self.ticket)
        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.closed_at)

    def test_status_change_records_a_system_event(self):
        apply_actions(self._rule("resolved"), self.ticket)
        event = TicketMessage.objects.filter(
            kind="system", body__startswith="Status changed"
        ).first()
        self.assertIsNotNone(event)
        self.assertIn("Resolved", event.body)

    def test_pending_pauses_the_sla_clock(self):
        """The #32 root cause: the status was written without a signal, so the
        SLA receivers never saw it and a rule-set Pending kept counting down."""
        from apps.sla.models import SLATarget
        from apps.sla.service import apply_sla

        SLATarget.objects.update_or_create(
            priority="low",
            defaults={"response_minutes": 60, "resolution_minutes": 120, "active": True},
        )
        apply_sla(self.ticket)
        self.assertIsNone(self.ticket.sla_paused_at)
        rule = AutomationRule.objects.create(
            name="pend", trigger="on_reply", actions=[{"type": "set_status", "value": "pending"}]
        )
        run_rules(self.ticket, "on_reply")
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "pending")
        self.assertIsNotNone(self.ticket.sla_paused_at)
        self.assertEqual(AutomationRule.objects.get(pk=rule.pk).run_count, 1)

    def test_set_priority_alone_does_not_send_the_status_event(self):
        from apps.tickets.events import ticket_status_changed

        rule = AutomationRule(actions=[{"type": "set_priority", "value": "high"}])
        with mock.patch.object(ticket_status_changed, "send") as send:
            apply_actions(rule, self.ticket)
        send.assert_not_called()


class RunCountTests(TestCase):
    """The run counter is written from the stored row, never from the copy this
    pass loaded out of the loop."""

    def setUp(self):
        self.user = User.objects.create_user("u", "u@x.com", "p")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.user)

    def test_run_count_survives_a_stale_copy_of_the_rule(self):
        """The #38 repro: run_rules wrote ``run_count=rule.run_count + 1``, the
        value it read at the start of the loop, so a count earned in the meantime
        was overwritten. Here another pass counts the rule between that read and
        this pass's write; both counts have to land."""
        rule = AutomationRule.objects.create(
            name="r", trigger="on_reply", actions=[{"type": "set_priority", "value": "high"}]
        )
        counted_once = AutomationRule.objects.get(pk=rule.pk)

        def overlapping(worker_rule, ticket, actor=None):
            """The rule this pass holds is one count behind by the time it
            writes; a second increment arriving now must survive that write."""
            if worker_rule.run_count != 0:
                return []
            AutomationRule.objects.filter(pk=worker_rule.pk).update(run_count=F("run_count") + 1)
            return apply_actions(worker_rule, ticket, actor=actor)

        with mock.patch.object(engine, "apply_actions", side_effect=overlapping):
            matched = run_rules(self.ticket, "on_reply")
        self.assertEqual(matched, 1)
        self.assertEqual(counted_once.run_count, 0)
        self.assertEqual(AutomationRule.objects.get(pk=rule.pk).run_count, 2)


class AddTagActionTests(TestCase):
    """``tags`` is a comma-joined string (#15), so a value carrying a comma
    cannot be stored whole — it would read back as two tags."""

    def setUp(self):
        self.user = User.objects.create_user("u", "u@x.com", "p")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.user)

    def _rule(self, value):
        return AutomationRule(actions=[{"type": "add_tag", "value": value}])

    def test_comma_in_a_value_does_not_become_two_tags_on_the_next_read(self):
        apply_actions(self._rule("billing, urgent"), self.ticket)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.tag_list, ["billing", "urgent"])

    def test_repeated_add_is_idempotent(self):
        rule = self._rule("a,b")
        apply_actions(rule, self.ticket)
        apply_actions(rule, self.ticket)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.tag_list, ["a", "b"])

    def test_existing_tags_survive_a_new_one(self):
        self.ticket.tags = "billing"
        self.ticket.save()
        apply_actions(self._rule("urgent"), self.ticket)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.tag_list, ["billing", "urgent"])


class AssignActionTests(TestCase):
    """The ticket header and lists render ``assigned_users``, so an assignment
    that only moves the lead leaves them saying "Unassigned" (#24)."""

    def setUp(self):
        self.user = User.objects.create_user("u", "u@x.com", "p")
        self.agent = User.objects.create_user("agent", "a@x.com", "p", role="agent")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.user)

    def _rule(self):
        return AutomationRule(actions=[{"type": "assign", "value": self.agent.pk}])

    def test_assign_shows_up_in_the_visible_assignment(self):
        apply_actions(self._rule(), self.ticket)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.assigned_to, self.agent)
        self.assertIn(self.agent, self.ticket.assigned_users.all())

    def test_assign_notifies_the_agent_once(self):
        apply_actions(self._rule(), self.ticket, actor=self.user)
        self.assertEqual(
            Notification.objects.filter(recipient=self.agent, ticket=self.ticket).count(), 1
        )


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
