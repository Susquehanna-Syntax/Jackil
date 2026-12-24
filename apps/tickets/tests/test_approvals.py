from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.automation.engine import run_rules
from apps.automation.models import AutomationRule
from apps.inbox.models import Inbox, OutboundEmail
from apps.notifications.models import Notification
from apps.tenancy.models import Organization
from apps.tickets.approvals import CannotDecide, approval_for, decide, request_approval
from apps.tickets.filters import filter_tickets
from apps.tickets.models import Ticket
from apps.tickets.services import change_status_and_priority


class ApprovalCase(TestCase):
    def setUp(self):
        self.customer = self.person("cust", "customer")
        self.agent = self.person("agent", "agent")
        self.ann, self.bob = self.person("ann", "admin"), self.person("bob", "agent")
        self.ticket = Ticket.objects.create(
            title="Laptop", description="D", created_by=self.customer
        )

    def person(self, name, role, **extra):
        return User.objects.create_user(name, f"{name}@x.com", "p", role=role, **extra)

    def ask(self, *people, mode="any"):
        return request_approval(self.ticket, people, self.agent, mode)

    def answer(self, person, decision, comment=""):
        # From another copy of the ticket, as a request would have it.
        ticket = Ticket.objects.get(pk=self.ticket.pk)
        decide(ticket.approvals.get(approver=person), person, decision, comment)
        self.ticket.refresh_from_db()

    def states(self):
        rows = self.ticket.approvals.order_by("approver__username")
        return dict(rows.values_list("approver__username", "status"))

    def events(self):
        return list(self.ticket.messages.filter(kind="system").values_list("body", flat=True))


class ApprovalTests(ApprovalCase):
    def test_request_moves_ticket_to_awaiting_approval(self):
        Inbox.objects.create(name="A", email_address="help@a.com", is_default=True)
        self.assertEqual(self.ask(self.ann, self.bob), [self.ann, self.bob])
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "awaiting_approval")
        self.assertIn("Approval requested from ann, bob", self.events())
        told = Notification.objects.filter(verb__startswith="Your approval is needed")
        self.assertEqual({n.recipient for n in told}, {self.ann, self.bob})
        mail = OutboundEmail.objects.filter(subject__contains="Your approval is needed")
        self.assertEqual(mail.count(), 2)
        self.assertIn(reverse("tickets:ticket_detail", args=[self.ticket.pk]), mail[0].body)

    def test_any_mode_first_approval_reopens_ticket(self):
        self.ask(self.ann, self.bob)
        self.answer(self.bob, "approved", "Fine")
        self.assertEqual(self.ticket.status, "open")
        self.assertEqual(self.states(), {"ann": "cancelled", "bob": "approved"})
        self.assertIn("Approved by bob: Fine", self.events())
        self.assertTrue(self.customer.notifications.filter(verb='Approved: "Laptop"').exists())
        with self.assertRaises(CannotDecide):
            self.answer(self.ann, "rejected")
        self.assertEqual(self.ticket.status, "open")

    def test_all_mode_needs_every_approval(self):
        self.ask(self.ann, self.bob, mode="all")
        self.answer(self.bob, "approved")
        self.assertEqual(self.ticket.status, "awaiting_approval")
        self.assertFalse(self.customer.notifications.exists())
        self.answer(self.ann, "approved")
        self.assertEqual(self.ticket.status, "open")

    def test_rejection_returns_ticket_to_open(self):
        self.ask(self.ann, self.bob, mode="all")
        self.answer(self.ann, "rejected", "Too dear")
        self.assertEqual((self.ticket.status, self.ticket.closed_at), ("open", None))
        self.assertEqual(self.states(), {"ann": "rejected", "bob": "cancelled"})
        self.assertIn("Rejected by ann: Too dear", self.events())
        self.assertNotIn("Moved on without", " ".join(self.events()))

    def test_only_named_approver_can_decide(self):
        self.ask(self.ann)
        approval = self.ticket.approvals.get()
        for person in (self.bob, self.agent, self.customer):
            with self.assertRaises(CannotDecide):
                decide(approval, person, "approved")
        with self.assertRaises(ValueError):
            decide(approval, self.ann, "cancelled")
        self.assertEqual(self.states(), {"ann": "pending"})

    def test_somebody_who_left_the_staff_cannot_decide(self):
        self.ask(self.ann, self.bob)
        User.objects.filter(pk=self.ann.pk).update(role="customer")
        elsewhere = Organization.objects.create(name="Beta", slug="beta")
        User.objects.filter(pk=self.bob.pk).update(organization=elsewhere)
        self.assertIsNone(approval_for(self.ticket, User.objects.get(pk=self.ann.pk)))
        self.assertIsNone(approval_for(self.ticket, User.objects.get(pk=self.bob.pk)))

    def test_nobody_approves_their_own_request(self):
        Ticket.objects.filter(pk=self.ticket.pk).update(created_by=self.ann)
        self.assertEqual(self.ask(self.ann, self.bob), [self.bob])
        self.ticket.refresh_from_db()
        # Nor once it is made theirs.
        Ticket.objects.filter(pk=self.ticket.pk).update(created_by=self.bob)
        with self.assertRaises(CannotDecide):
            self.answer(self.bob, "approved")

    def test_only_staff_of_the_organization_are_asked(self):
        beta = Organization.objects.create(name="Beta", slug="beta")
        stranger = self.person("eve", "admin", organization=beta)
        gone = self.person("gone", "agent", is_active=False)
        self.assertEqual(self.ask(stranger, gone, self.customer), [])
        self.assertEqual(self.ticket.status, "open")
        self.assertIn("nobody was found", self.events()[-1])

    def test_sla_clock_paused_while_awaiting_approval(self):
        self.ticket.refresh_from_db()
        due = self.ticket.resolution_due
        self.ask(self.ann)
        self.assertIsNotNone(self.ticket.sla_paused_at)
        Ticket.objects.update(sla_paused_at=timezone.now() - timedelta(days=30))
        self.answer(self.ann, "approved")
        self.assertIsNone(self.ticket.sla_paused_at)
        self.assertGreater(self.ticket.resolution_due, due)

    def test_moving_the_ticket_on_ends_the_waiting(self):
        self.ask(self.ann)
        change_status_and_priority(self.ticket, self.agent, status="in_progress")
        self.assertEqual(self.states(), {"ann": "cancelled"})
        self.assertIn("Moved on without the approval of ann", self.events())
        with self.assertRaises(CannotDecide):
            self.answer(self.ann, "approved")
        self.assertEqual(self.ticket.status, "in_progress")

    def test_the_status_cannot_be_set_by_hand(self):
        with self.assertRaises(ValueError):
            change_status_and_priority(self.ticket, self.agent, status="awaiting_approval")

    def test_asking_more_people_never_loosens_the_request(self):
        self.ask(self.ann, mode="all")
        self.assertEqual(self.ask(self.ann, self.bob, mode="any"), [self.bob])
        self.answer(self.ann, "approved")
        self.assertEqual(self.ticket.status, "awaiting_approval")
        self.assertEqual(self.ask(self.ann), [], "an answer given stands")
        self.answer(self.bob, "approved")
        self.assertEqual(self.ticket.status, "open")
        self.assertEqual(self.ask(self.ann), [self.ann], "but a new round asks again")

    def test_finished_tickets_are_left_alone(self):
        change_status_and_priority(self.ticket, self.agent, status="resolved")
        self.assertEqual(self.ask(self.ann), [])
        self.assertEqual(self.ticket.status, "resolved")


class ApprovalPageTests(ApprovalCase):
    def post(self, person, **data):
        self.client.force_login(person)
        url = reverse("tickets:ticket_detail", args=[self.ticket.pk])
        response = self.client.post(url, data, follow=True)
        self.ticket.refresh_from_db()
        return response

    def test_ask_and_answer(self):
        response = self.post(self.agent, action="request_approval", approvers=[self.ann.pk])
        self.assertEqual(self.ticket.status, "awaiting_approval")
        self.assertNotContains(response, 'value="approved"')
        self.client.force_login(self.ann)
        url = reverse("tickets:ticket_detail", args=[self.ticket.pk])
        self.assertContains(self.client.get(url), 'value="approved"')
        waiting = filter_tickets(Ticket.objects.all(), {"assigned": "approval"}, self.ann)
        self.assertEqual(list(waiting), [self.ticket])
        self.post(self.bob, action="approve", decision="approved")
        self.assertEqual(self.ticket.status, "awaiting_approval")
        self.post(self.ann, action="approve", decision="maybe")
        self.assertEqual(self.ticket.status, "awaiting_approval")
        response = self.post(self.ann, action="approve", decision="approved", comment="Yes")
        self.assertEqual(self.ticket.status, "open")
        self.assertNotContains(response, 'value="approved"')

    def test_customers_see_the_status_only(self):
        self.ask(self.ann)
        response = self.post(self.customer, action="request_approval", approvers=[self.bob.pk])
        self.assertContains(response, "Awaiting approval")
        self.assertNotContains(response, "approval-list")
        self.assertEqual(self.states(), {"ann": "pending"})
        self.post(self.customer, action="approve", decision="approved")
        self.assertEqual(self.ticket.status, "awaiting_approval")

    def test_managing_a_waiting_ticket_keeps_it_waiting(self):
        self.ask(self.ann)
        self.post(self.agent, action="manage", status="awaiting_approval", priority="high")
        self.assertEqual((self.ticket.status, self.ticket.priority), ("awaiting_approval", "high"))
        self.assertEqual(self.states(), {"ann": "pending"})

    def test_the_status_is_refused_where_people_pick_one(self):
        self.post(self.agent, action="manage", status="awaiting_approval")
        self.assertEqual(self.ticket.status, "open")
        url = reverse("tickets:ticket_edit", args=[self.ticket.pk])
        data = {"title": "T", "description": "D", "status": "awaiting_approval"}
        self.assertEqual(self.client.post(url, data).status_code, 400)


class ApprovalRuleTests(ApprovalCase):
    def rule(self, value, trigger="on_reply"):
        return AutomationRule.objects.create(
            name="R", trigger=trigger, actions=[{"type": "request_approval", "value": value}]
        )

    def test_request_approval_action(self):
        self.rule(f"{self.ann.pk}, bob")
        self.assertEqual(run_rules(self.ticket, "on_reply"), 1)
        self.assertEqual(self.states(), {"ann": "pending", "bob": "pending"})
        self.assertEqual(self.ticket.status, "awaiting_approval")

    def test_request_approval_drops_customer_pk(self):
        self.rule([self.customer.pk, self.ann.pk])
        run_rules(self.ticket, "on_reply")
        self.assertEqual(self.states(), {"ann": "pending"})
        self.assertIn(f"Cannot approve tickets: {self.customer.pk}", self.events())

    def test_a_rule_asks_somebody_once(self):
        self.rule("ann", trigger="on_status_change")
        change_status_and_priority(self.ticket, self.agent, status="in_progress")
        self.assertEqual(self.ticket.status, "awaiting_approval")
        self.answer(self.ann, "rejected")
        self.assertEqual(self.ticket.status, "open")


class ApprovalApiTests(ApprovalCase):
    @patch("apps.licensing.service.has_feature", new=lambda slug: True)
    def test_the_api_cannot_set_the_status(self):
        self.client.force_login(self.agent)
        url = reverse("api:ticket-detail", args=[self.ticket.pk])
        send = {"content_type": "application/json"}
        response = self.client.patch(url, {"status": "awaiting_approval"}, **send)
        self.assertEqual(response.status_code, 400)
        self.ask(self.ann)
        same = {"status": "awaiting_approval", "title": "New"}
        self.assertEqual(self.client.patch(url, same, **send).status_code, 200)
        self.assertEqual(self.states(), {"ann": "pending"})
