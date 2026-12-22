from unittest.mock import patch

from django.test import TestCase

from apps.accounts.models import User
from apps.automation.engine import apply_actions
from apps.automation.models import AutomationRule
from apps.tickets.models import Ticket


class ApplyActionsPinnedTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("u", "u@x.com", "p")
        self.agent = User.objects.create_user("agent", "a@x.com", "p", role="agent")
        self.ticket = Ticket.objects.create(
            title="T", description="D", created_by=self.user, priority="low"
        )

    def test_non_list_actions_and_unhashable_types_are_ignored(self):
        rule = AutomationRule(actions={"type": "add_note", "value": "ignored"})
        self.assertEqual(apply_actions(rule, self.ticket), [])

        rule.actions = [
            {"type": ["add_note"], "value": "ignored"},
            {"type": {"name": "add_note"}, "value": "ignored"},
        ]
        self.assertEqual(apply_actions(rule, self.ticket), [])

    def test_empty_and_invalid_values_are_not_applied(self):
        rule = AutomationRule(
            actions=[
                {"type": "set_priority", "value": "urgent"},
                {"type": "add_tag", "value": ""},
                {"type": "assign", "value": ""},
                {"type": "assign_group", "value": ""},
                {"type": "add_note", "value": ""},
                {"type": "request_approval", "value": ""},
            ]
        )

        self.assertEqual(apply_actions(rule, self.ticket), [])
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.priority, "low")
        self.assertEqual(self.ticket.tag_list, [])
        self.assertIsNone(self.ticket.assigned_to)

    def test_sending_actions_run_after_the_ticket_is_saved(self):
        rule = AutomationRule(
            actions=[
                {"type": "assign", "value": self.agent.pk},
                {
                    "type": "send_email",
                    "value": {"to": "requester", "subject": "s", "body": "b"},
                },
                {"type": "add_note", "value": "after"},
            ]
        )

        def run(atype, value, ticket, actor):
            self.assertEqual(atype, "send_email")
            self.assertEqual(ticket.assigned_to, self.agent)
            self.assertIn(self.agent, ticket.assigned_users.all())
            return True

        with patch("apps.automation.engine.outgoing.run", side_effect=run) as send:
            applied = apply_actions(rule, self.ticket)

        self.assertEqual(applied, ["assign", "add_note", "send_email"])
        send.assert_called_once()
