from datetime import timedelta
from unittest import mock
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db.models import F
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.automation import engine
from apps.automation.engine import apply_actions, rule_matches, run_rules
from apps.automation.models import AssignmentGroup, AutomationFiring, AutomationRule, Macro
from apps.notifications.models import Notification
from apps.tenancy.models import Organization
from apps.tickets.models import Tag, Ticket, TicketMessage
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
        self.assertIn("escalated", self.ticket.tag_list)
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
    """A rule's value is comma-separated, like the tags box on a ticket."""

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
        self.ticket.tags.add(Tag.objects.create(name="billing"))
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


class TimerRuleBase(TestCase):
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


class TimerRuleTests(TimerRuleBase):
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


class TimerRuleEdgeTests(TimerRuleBase):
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

    def test_a_ticket_resolved_again_is_closed_again(self):
        self._auto_close_rule("resolved")
        ticket = self._ticket_in_status("resolved", 25)
        call_command("run_automation_timers")
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "closed")
        change_status_and_priority(ticket, self.user, status="open")
        change_status_and_priority(ticket, self.user, status="resolved")
        # The second resolve happened after the first firing, and 25 hours pass.
        AutomationFiring.objects.update(fired_at=timezone.now() - timedelta(hours=50))
        Ticket.objects.update(status_changed_at=timezone.now() - timedelta(hours=25))
        call_command("run_automation_timers")
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "closed")

    def test_a_rule_that_changes_the_status_does_not_refire(self):
        AutomationRule.objects.create(
            name="Nudge",
            trigger="on_timer",
            conditions=[{"field": "assigned", "op": "eq", "value": "false"}],
            actions=[
                {"type": "set_status", "value": "pending"},
                {"type": "add_note", "value": "nudged"},
            ],
        )
        ticket = self._ticket_in_status("open", 10)
        call_command("run_automation_timers")
        call_command("run_automation_timers")
        self.assertEqual(self._notes(ticket).filter(body__contains="nudged").count(), 1)

    def test_a_failing_rule_leaves_nothing_behind_and_others_run(self):
        for name in ("bad", "good"):
            AutomationRule.objects.create(
                name=name,
                trigger="on_timer",
                actions=[{"type": "add_note", "value": name}],
            )
        ticket = self._ticket_in_status("open", 1)
        real = apply_actions

        def failing(rule, *args, **kwargs):
            real(rule, *args, **kwargs)
            if rule.name == "bad":
                raise RuntimeError("halfway")

        with (
            patch("apps.automation.engine.apply_actions", failing),
            self.assertLogs("apps.automation.engine", "ERROR"),
        ):
            call_command("run_automation_timers")
        self.assertEqual(
            list(self._notes(ticket).values_list("body", flat=True)), ["Automation note: good"]
        )

    def test_an_edit_made_during_the_sweep_is_kept(self):
        self._auto_close_rule("pending")
        ticket = self._ticket_in_status("pending", 25)
        real = rule_matches
        calls = []

        def edit_then_match(rule, swept):
            calls.append(swept.pk)
            if len(calls) == 1:  # after the sweep read the row, before it acts
                Ticket.objects.filter(pk=ticket.pk).update(title="Edited meanwhile")
            return real(rule, swept)

        with patch("apps.automation.engine.rule_matches", edit_then_match):
            call_command("run_automation_timers")
        ticket.refresh_from_db()
        self.assertEqual((ticket.status, ticket.title), ("closed", "Edited meanwhile"))

    def test_a_reply_during_the_sweep_stops_the_close(self):
        self._auto_close_rule("pending")
        ticket = self._ticket_in_status("pending", 25)
        real = rule_matches

        def reopen_then_match(rule, swept):
            matched = real(rule, swept)
            Ticket.objects.filter(pk=ticket.pk).update(status="open")
            return matched

        with patch("apps.automation.engine.rule_matches", reopen_then_match):
            call_command("run_automation_timers")
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "open")

    def test_reloading_a_ticket_does_not_restart_the_clock(self):
        ticket = self._ticket_in_status("pending", 100)
        changed = timezone.now() - timedelta(hours=50)
        Ticket.objects.filter(pk=ticket.pk).update(status="open", status_changed_at=changed)
        ticket.refresh_from_db()
        ticket.save()
        partial = Ticket.objects.only("title").get(pk=ticket.pk)
        self.assertEqual(partial.status, "open")  # loads the deferred field
        partial.save()
        ticket.refresh_from_db()
        self.assertEqual(ticket.status_changed_at, changed)


class AssignmentGroupActionTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user("c", "c@x.com", "p")
        self.agent1 = User.objects.create_user("a1", "a1@x.com", "p", role="agent")
        self.agent2 = User.objects.create_user("a2", "a2@x.com", "p", role="agent")
        self.admin = User.objects.create_user("adm", "adm@x.com", "p", role="admin")
        self.group = AssignmentGroup.objects.create(name="Tier 1", strategy="round_robin")
        self.rule = AutomationRule(actions=[{"type": "assign_group", "value": self.group.pk}])

    def _ticket(self, assigned_to=None, status="open"):
        return Ticket.objects.create(
            title="T",
            description="d",
            created_by=self.customer,
            assigned_to=assigned_to,
            status=status,
        )

    def _event_bodies(self, ticket):
        return list(
            TicketMessage.objects.filter(ticket=ticket, kind="system").values_list(
                "body", flat=True
            )
        )

    def test_round_robin_cycles_members(self):
        self.group.members.set([self.agent1, self.agent2])
        tickets = [self._ticket() for _ in range(3)]
        for ticket in tickets:
            applied = apply_actions(self.rule, ticket)
            ticket.refresh_from_db()
            self.assertEqual(applied, ["assign_group"])
        self.assertEqual(
            [t.assigned_to_id for t in tickets],
            [self.agent1.pk, self.agent2.pk, self.agent1.pk],
        )
        self.group.refresh_from_db()
        self.assertEqual(self.group.last_index, 1)
        self.assertIn("Assigned to a1", self._event_bodies(tickets[0]))
        # The header and lists read assigned_users; the history reads events.
        self.assertEqual(list(tickets[0].assigned_users.all()), [self.agent1])
        event = tickets[0].events.get(field="assigned_to")
        self.assertEqual((event.old_value, event.new_value), ("", "a1"))
        self.assertTrue(
            Notification.objects.filter(recipient=self.agent1, ticket=tickets[0]).exists()
        )

    def test_round_robin_includes_admin_members(self):
        self.group.members.set([self.admin])
        ticket = self._ticket()
        apply_actions(self.rule, ticket)
        ticket.refresh_from_db()
        self.assertEqual(ticket.assigned_to, self.admin)

    def test_least_loaded_picks_idle_agent(self):
        self.group.strategy = "least_loaded"
        self.group.save()
        # Membership order must not matter: candidates are ranked by load.
        self.group.members.set([self.agent2, self.agent1])
        self._ticket(assigned_to=self.agent1)
        self._ticket(assigned_to=self.agent1, status="in_progress")
        self._ticket(assigned_to=self.agent2, status="pending")
        # Finished work is not load.
        self._ticket(assigned_to=self.agent1, status="resolved")
        ticket = self._ticket()
        apply_actions(self.rule, ticket)
        ticket.refresh_from_db()
        self.assertEqual(ticket.assigned_to, self.agent2)
        self.assertIn("Assigned to a2", self._event_bodies(ticket))

    def test_least_loaded_ties_go_to_lowest_pk(self):
        self.group.strategy = "least_loaded"
        self.group.save()
        self.group.members.set([self.agent2, self.agent1])
        ticket = self._ticket()
        apply_actions(self.rule, ticket)
        ticket.refresh_from_db()
        self.assertEqual(ticket.assigned_to, self.agent1)

    def test_group_without_members_records_event(self):
        ticket = self._ticket()
        self.assertEqual(apply_actions(self.rule, ticket), [])
        ticket.refresh_from_db()
        self.assertIsNone(ticket.assigned_to)
        self.assertIn("No agent available in Tier 1", self._event_bodies(ticket))
        self.assertFalse(Notification.objects.exists())

    def test_customer_member_excluded(self):
        self.group.members.set([self.customer])
        ticket = self._ticket()
        apply_actions(self.rule, ticket)
        ticket.refresh_from_db()
        self.assertIsNone(ticket.assigned_to)
        self.assertIn("No agent available in Tier 1", self._event_bodies(ticket))
        self.group.members.add(self.agent1)
        apply_actions(self.rule, ticket)
        ticket.refresh_from_db()
        self.assertEqual(ticket.assigned_to, self.agent1)

    def test_inactive_member_excluded(self):
        self.agent1.is_active = False
        self.agent1.save(update_fields=["is_active"])
        self.group.members.set([self.agent1])
        ticket = self._ticket()
        apply_actions(self.rule, ticket)
        ticket.refresh_from_db()
        self.assertIsNone(ticket.assigned_to)
        self.assertIn("No agent available in Tier 1", self._event_bodies(ticket))

    def test_unknown_group_is_ignored(self):
        rule = AutomationRule(actions=[{"type": "assign_group", "value": self.group.pk + 100}])
        ticket = self._ticket()
        self.assertEqual(apply_actions(rule, ticket), [])
        ticket.refresh_from_db()
        self.assertIsNone(ticket.assigned_to)
        self.assertEqual(self._event_bodies(ticket), [])

    def test_assign_action_unchanged(self):
        rule = AutomationRule(actions=[{"type": "assign", "value": self.agent2.pk}])
        ticket = self._ticket()
        apply_actions(rule, ticket)
        ticket.refresh_from_db()
        self.assertEqual(ticket.assigned_to, self.agent2)
        self.assertEqual(self._event_bodies(ticket), [])

    def test_a_group_of_another_organization_is_ignored(self):
        self.group.members.set([self.agent1])
        self.group.organization = Organization.objects.create(name="Other", slug="other")
        self.group.save()
        ticket = self._ticket()
        self.assertEqual(apply_actions(self.rule, ticket), [])
        ticket.refresh_from_db()
        self.assertIsNone(ticket.assigned_to)


class MacroRenderTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            "customer", "customer@x.com", "p", first_name="Sue"
        )
        self.agent = User.objects.create_user(
            "agent", "agent@x.com", "p", role="agent", first_name="Ada"
        )
        self.ticket = Ticket.objects.create(
            title="Printer", description="D", created_by=self.customer
        )
        self.macro = Macro.objects.create(
            name="Greeting",
            body="Hi {{requester.first_name}} {{ticket.key}} {{ticket.unknown}}",
        )

    def render(self, ticket=None):
        return self.client.get(
            reverse("tickets:macro_render"),
            {"macro": self.macro.pk, "ticket": (ticket or self.ticket).pk},
        )

    def test_macro_render_returns_rendered_body_and_unknown_names(self):
        self.client.force_login(self.agent)
        response = self.render()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "body": f"Hi Sue {self.ticket.display_key} " + "{{ticket.unknown}}",
                "unknown": ["ticket.unknown"],
                "does": "",
            },
        )

    def test_macro_render_answers_404_to_ids_that_are_none(self):
        self.client.force_login(self.agent)
        for query in (
            "",
            "?macro=x&ticket=1",
            f"?macro={self.macro.pk}&ticket=",
            "?macro=²&ticket=1",
        ):
            with self.subTest(query=query):
                response = self.client.get(reverse("tickets:macro_render") + query)
                self.assertEqual(response.status_code, 404)

    def test_another_agents_own_macro_is_not_rendered(self):
        other = User.objects.create_user("other", "other@x.com", "p", role="agent")
        Macro.objects.filter(pk=self.macro.pk).update(is_shared=False, created_by=other)
        self.client.force_login(self.agent)
        self.assertEqual(self.render().status_code, 404)

    def test_macro_render_refuses_customers(self):
        self.client.force_login(self.customer)
        self.assertEqual(self.render().status_code, 403)

    def test_macro_render_refuses_ticket_outside_permission(self):
        other = Organization.objects.create(
            name="Other", slug="other-macro-render", ticket_key_prefix="OTH"
        )
        ticket = Ticket.objects.create(
            title="Other", description="D", created_by=self.customer, organization=other
        )
        self.client.force_login(self.agent)
        self.assertEqual(self.render(ticket).status_code, 404)


class MacroActionTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user("customer", "customer@x.com", "p")
        self.agent = User.objects.create_user("agent", "agent@x.com", "p", role="agent")
        self.admin = User.objects.create_user("boss", "boss@x.com", "p", role="admin")
        self.ticket = Ticket.objects.create(
            title="Printer", description="D", created_by=self.customer, priority="low"
        )
        self.macro = Macro.objects.create(
            name="Done",
            body="Fixed.",
            actions=[
                {"type": "set_status", "value": "resolved"},
                {"type": "set_priority", "value": "high"},
                {"type": "assign", "value": self.admin.pk},
                {"type": "add_tag", "value": "printer, paper"},
            ],
        )
        self.client.force_login(self.agent)
        self.url = reverse("tickets:ticket_detail", args=[self.ticket.pk])

    def send(self, **data):
        data = {"action": "message", "body": "Fixed.", "macro": self.macro.pk} | data
        self.assertEqual(self.client.post(self.url, data).status_code, 302)
        self.ticket.refresh_from_db()

    def said(self, kind):
        return TicketMessage.objects.filter(ticket=self.ticket, kind=kind)

    def test_sending_does_all_of_it_in_the_agents_name(self):
        self.send(cc="cc@x.com", attachments=SimpleUploadedFile("a.txt", b"x"))
        self.assertEqual((self.ticket.status, self.ticket.priority), ("resolved", "high"))
        self.assertEqual(list(self.ticket.assigned_users.all()), [self.admin])
        self.assertEqual(set(self.ticket.tag_list), {"printer", "paper"})
        self.assertIsNotNone(self.ticket.closed_at)
        # What the form had besides the text is still there.
        self.assertEqual(self.ticket.cc, "cc@x.com")
        self.assertEqual(self.said("reply").get().attachments.count(), 1)
        for kind in ("status", "priority", "assignees"):
            self.assertEqual(self.ticket.events.get(kind=kind).actor, self.agent)

    def test_a_note_stays_a_note(self):
        self.send(message_kind="note")
        self.assertEqual(self.ticket.status, "resolved")
        self.assertEqual(self.said("note").get().body, "Fixed.")
        self.assertFalse(self.said("reply").exists())

    def test_the_message_and_the_changes_go_together(self):
        with patch("apps.automation.macros.add_assignee", side_effect=ValidationError("No")):
            self.send()
        self.assertEqual((self.ticket.status, self.ticket.tag_list), ("open", []))
        self.assertFalse(self.said("reply").exists())
        with patch("apps.tickets.views.post_message", side_effect=ValidationError("No")):
            self.send()
        self.assertEqual(self.ticket.status, "open")

    def test_only_macros_the_agent_can_use_and_only_for_staff(self):
        theirs = Organization.objects.create(name="Beta", slug="beta")
        for change in ({"is_shared": False, "created_by": self.admin}, {"organization": theirs}):
            Macro.objects.filter(pk=self.macro.pk).update(**change)
            self.send()
            self.assertEqual(self.ticket.status, "open")
        Macro.objects.filter(pk=self.macro.pk).update(
            is_shared=True, organization=self.ticket.organization
        )
        self.send(macro=["x", "9" * 30, "²"])
        self.client.force_login(self.customer)
        self.send()
        self.assertEqual(self.ticket.status, "open")

    def test_an_assignee_who_left_is_skipped(self):
        User.objects.filter(pk=self.admin.pk).update(is_active=False)
        answer = self.client.get(
            reverse("tickets:macro_render"), {"macro": self.macro.pk, "ticket": self.ticket.pk}
        ).json()
        self.assertEqual(answer["does"], "status Resolved, priority High, tag printer, paper")
        self.send(body="")
        self.assertEqual(self.ticket.status, "resolved")
        self.assertFalse(self.ticket.assigned_users.exists() or self.said("reply").exists())

    def test_the_form_has_a_field_for_each_and_refuses_other_values(self):
        self.client.force_login(self.admin)
        url = reverse("console:macro_edit", args=[self.macro.pk])
        initial = self.client.get(url).context["form"].initial
        self.assertEqual((initial["set_status"], initial["assign"]), ("resolved", self.admin.pk))
        beta = Organization.objects.create(name="Beta", slug="beta")
        stranger = User.objects.create_user("eve", role="agent", organization=beta)
        base = {"name": "Done", "body": "Fixed.", "is_shared": "on"}
        for wrong in ({"set_status": "gone"}, {"assign": stranger.pk}, {"assign": "x"}):
            with self.subTest(wrong=wrong):
                self.assertEqual(self.client.post(url, base | wrong).status_code, 200)
        self.assertEqual(self.client.post(url, base | {"set_priority": "low"}).status_code, 302)
        self.macro.refresh_from_db()
        self.assertEqual(self.macro.actions, [{"type": "set_priority", "value": "low"}])


class RulePriorityTests(TestCase):
    def test_it_is_in_the_history_once_and_the_sla_hears_of_it(self):
        ticket = Ticket.objects.create(title="T", description="D", priority="low")
        rule = AutomationRule(actions=[{"type": "set_priority", "value": "high"}])
        with patch("apps.sla.service.apply_sla") as apply_sla:
            apply_actions(rule, ticket)
        apply_sla.assert_called_once()
        event = ticket.events.get(field="priority")
        self.assertEqual(
            (event.kind, event.old_value, event.new_value), ("automation", "low", "high")
        )
