from datetime import timedelta
from unittest import mock

from django.contrib import admin
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.automation.engine import run_rules
from apps.automation.models import AutomationRule
from apps.sla.service import escalate
from apps.tickets.models import Ticket, TicketEvent
from apps.tickets.services import change_status_and_priority, record_event


class TicketHistoryTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.agent2 = User.objects.create_user(username="agent2", password="pass", role="agent")
        self.ticket = Ticket.objects.create(
            title="T", description="D", created_by=self.customer, priority="medium"
        )

    def changes(self, kind=None):
        qs = TicketEvent.objects.filter(ticket=self.ticket).exclude(kind="created")
        return qs.filter(kind=kind) if kind else qs

    def manage(self, **data):
        payload = {
            "action": "manage",
            "status": self.ticket.status,
            "priority": self.ticket.priority,
            "assigned_users": "",
            "due_at": "",
        }
        payload.update(data)
        self.client.force_login(self.agent)
        return self.client.post(reverse("tickets:ticket_detail", args=[self.ticket.pk]), payload)

    def test_status_change_writes_event(self):
        change_status_and_priority(self.ticket, self.agent, status="in_progress")
        events = self.changes("status")
        self.assertEqual(events.count(), 1)
        event = events.get()
        self.assertEqual(event.actor, self.agent)
        self.assertEqual(event.field, "status")
        self.assertEqual(event.old_value, "open")
        self.assertEqual(event.new_value, "in_progress")

    def test_status_change_from_manage_form_writes_one_event(self):
        self.manage(status="pending")
        self.assertEqual(self.changes("status").count(), 1)
        self.assertEqual(self.changes("status").get().new_value, "pending")

    def test_priority_change_writes_event(self):
        change_status_and_priority(self.ticket, self.agent, priority="high")
        event = self.changes("priority").get()
        self.assertEqual(event.actor, self.agent)
        self.assertEqual(event.old_value, "medium")
        self.assertEqual(event.new_value, "high")

    def test_assignee_change_writes_event_with_usernames(self):
        self.manage(assigned_users=str(self.agent2.pk))
        event = self.changes("assignees").get()
        self.assertEqual(event.actor, self.agent)
        self.assertEqual(event.old_value, "")
        self.assertEqual(event.new_value, "agent2")

    def test_single_assignee_change_from_assign_view_writes_event(self):
        self.client.force_login(self.agent)
        self.client.post(
            reverse("tickets:ticket_assign", args=[self.ticket.pk]), {"user_id": self.agent2.pk}
        )
        event = self.changes("assignee").get()
        self.assertEqual(event.actor, self.agent)
        self.assertEqual(event.old_value, "")
        self.assertEqual(event.new_value, "agent2")

    def test_due_change_writes_event(self):
        self.manage(due_at="2026-12-20T10:00")
        event = self.changes("due").get()
        self.assertEqual(event.actor, self.agent)
        self.assertEqual(event.old_value, "")
        self.assertNotEqual(event.new_value, "")

    def test_no_event_when_value_unchanged(self):
        self.manage(status="open", priority="medium", assigned_users="")
        self.assertFalse(self.changes().exists())

    def test_created_event_on_create(self):
        event = TicketEvent.objects.get(ticket=self.ticket, kind="created")
        self.assertEqual(event.field, "status")
        self.assertEqual(event.old_value, "")
        self.assertEqual(event.new_value, "open")

    def test_automation_change_has_null_actor(self):
        AutomationRule.objects.create(
            name="Raise", trigger="on_reply", actions=[{"type": "set_priority", "value": "high"}]
        )
        run_rules(self.ticket, "on_reply", actor=self.agent)
        event = self.changes("automation").get()
        self.assertIsNone(event.actor)
        self.assertEqual(event.field, "priority")
        self.assertEqual(event.old_value, "medium")
        self.assertEqual(event.new_value, "high")

    def test_a_rules_status_change_is_one_event_and_not_the_agents(self):
        AutomationRule.objects.create(
            name="Wait", trigger="on_reply", actions=[{"type": "set_status", "value": "pending"}]
        )
        run_rules(self.ticket, "on_reply", actor=self.agent)
        event = self.changes().get()
        self.assertEqual((event.kind, event.field, event.actor), ("automation", "status", None))
        self.assertEqual((event.old_value, event.new_value), ("open", "pending"))

    def test_an_untouched_due_date_is_not_a_change(self):
        # The form shows minutes; the SLA clock sets seconds. Saving it back
        # unchanged neither trims the date nor records anything.
        due = timezone.now().replace(second=42, microsecond=7)
        Ticket.objects.filter(pk=self.ticket.pk).update(due_at=due)
        self.manage(due_at=timezone.localtime(due).strftime("%Y-%m-%dT%H:%M"))
        self.assertFalse(self.changes().exists())
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.due_at, due)

    def test_a_reply_by_email_that_reopens_is_recorded(self):
        from apps.inbox.ingest import ingest_email

        User.objects.filter(pk=self.customer.pk).update(email="cust@example.com")
        change_status_and_priority(self.ticket, self.agent, status="resolved")
        TicketEvent.objects.all().delete()
        ingest_email(
            f"From: cust@example.com\r\nTo: support+{self.ticket.pk}@jackil.local\r\n"
            "Subject: Re: T\r\nMessage-ID: <r1@example.com>\r\n\r\nStill broken".encode()
        )
        event = self.changes("status").get()
        self.assertEqual(event.actor, self.customer)
        self.assertEqual((event.old_value, event.new_value), ("resolved", "open"))

    def admin_login(self):
        boss = User.objects.create_superuser(username="boss", password="pass", role="admin")
        self.client.force_login(boss)
        return boss

    def test_admin_bulk_status_is_recorded(self):
        boss = self.admin_login()
        self.client.post(
            reverse("admin:tickets_ticket_changelist"),
            {"action": "bulk_close", "_selected_action": [self.ticket.pk]},
        )
        event = self.changes("status").get()
        self.assertEqual((event.actor, event.new_value), (boss, "closed"))

    def test_admin_form_changes_are_recorded(self):
        boss = self.admin_login()
        model_admin = admin.site._registry[Ticket]
        request = mock.Mock(user=boss)
        self.ticket.priority = "high"
        self.ticket.assigned_to = self.agent2
        form = mock.Mock(changed_data=["priority", "assigned_to", "title"])
        model_admin.save_model(request, self.ticket, form, change=True)
        self.assertEqual(
            sorted(self.changes().values_list("kind", "old_value", "new_value")),
            [("assignee", "", "agent2"), ("priority", "medium", "high")],
        )

    def test_admin_can_still_delete_a_ticket_with_history(self):
        self.admin_login()
        url = reverse("admin:tickets_ticket_delete", args=[self.ticket.pk])
        self.client.post(url, {"post": "yes"})
        self.assertFalse(Ticket.objects.filter(pk=self.ticket.pk).exists())

    def test_sla_breach_writes_event(self):
        escalate(self.ticket, ["resolution"])
        sla_event = self.changes("sla").get()
        self.assertIsNone(sla_event.actor)
        self.assertEqual(sla_event.field, "resolution")
        self.assertEqual(self.changes("priority").get().new_value, "high")

    def test_long_values_are_clipped_to_255(self):
        record_event(self.ticket, self.agent, "due", "due", "x" * 300, "y" * 300)
        event = self.changes("due").get()
        self.assertEqual(len(event.old_value), 255)
        self.assertEqual(len(event.new_value), 255)

    def test_history_shown_to_staff(self):
        change_status_and_priority(self.ticket, self.agent, status="closed")
        self.client.force_login(self.agent)
        response = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertIn("history", response.context)
        self.assertContains(response, "ticket-history")

    def test_history_hidden_from_customers(self):
        change_status_and_priority(self.ticket, self.agent, status="closed")
        self.client.force_login(self.customer)
        response = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("history", response.context)
        self.assertNotContains(response, "ticket-history")

    def test_history_block_hidden_when_empty(self):
        TicketEvent.objects.filter(ticket=self.ticket).delete()
        self.client.force_login(self.agent)
        response = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertNotContains(response, "ticket-history")

    def test_history_is_read_only_in_admin(self):
        model_admin = admin.site._registry[TicketEvent]
        request = mock.Mock()
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request))

    def test_events_ordered_oldest_first(self):
        base = timezone.now()
        TicketEvent.objects.filter(ticket=self.ticket).update(created_at=base)
        record_event(self.ticket, self.agent, "status", "status", "open", "pending")
        TicketEvent.objects.filter(field="status", old_value="open", new_value="pending").update(
            created_at=base + timedelta(minutes=1)
        )
        ordered = list(TicketEvent.objects.filter(ticket=self.ticket))
        self.assertEqual(ordered[0].kind, "created")
