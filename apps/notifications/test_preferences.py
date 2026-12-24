from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import Department, User
from apps.automation.models import AutomationRule
from apps.inbox.models import Inbox, OutboundEmail
from apps.tenancy.models import Organization
from apps.tickets.models import Ticket
from apps.tickets.services import post_message


class EmailPreferenceTests(TestCase):
    def setUp(self):
        self.inbox = Inbox.objects.create(
            name="Support", email_address="support@example.com", is_default=True, active=True
        )
        self.agent = User.objects.create_user("agent", "agent@example.com", "pw", role="agent")
        self.admin = User.objects.create_user("admin", "admin@example.com", "pw", role="admin")
        self.customer = User.objects.create_user(
            "customer", "customer@example.com", "pw", role="customer"
        )

    def _ticket(self, **kwargs):
        values = {
            "title": "Printer on fire",
            "description": "It burns",
            "created_by": self.customer,
            "requester_email": self.customer.email,
        }
        values.update(kwargs)
        return Ticket.objects.create(**values)

    def _assign(self, ticket, user=None):
        self.client.force_login(self.admin)
        return self.client.post(
            reverse("tickets:ticket_assign", args=[ticket.pk]),
            {"user_id": (user or self.agent).pk},
        )

    def test_default_preferences_send_assignment_email(self):
        ticket = self._ticket()

        self._assign(ticket)

        row = OutboundEmail.objects.get(to_addr=self.agent.email)
        self.assertIn(ticket.display_key, row.subject)

    def test_opt_out_suppresses_assignment_email(self):
        self.agent.preferences = {"email": {"assigned": False}}
        self.agent.save(update_fields=["preferences"])
        ticket = self._ticket()

        self._assign(ticket)

        self.assertFalse(OutboundEmail.objects.filter(to_addr=self.agent.email).exists())

    def test_the_choices_are_saved_and_the_profile_leaves_them_alone(self):
        self.client.force_login(self.agent)

        self.client.post(
            reverse("notifications:email"),
            {"email_assigned": "on", "email_customer_reply": "on"},
        )

        self.agent.refresh_from_db()
        self.assertEqual(
            self.agent.preferences["email"],
            {
                "assigned": True,
                "approval": False,
                "customer_reply": True,
                "unassigned": False,
                "sla_warning": False,
            },
        )
        self.client.post(reverse("accounts:profile"), {"email": self.agent.email})
        self.agent.refresh_from_db()
        self.assertTrue(self.agent.preferences["email"]["assigned"])

    def test_customers_have_no_choices(self):
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse("notifications:email")).status_code, 404)

    def test_unassigned_goes_to_department_members(self):
        department = Department.objects.create(name="Support")
        member = User.objects.create_user("member", "member@example.com", "pw", role="agent")
        department.members.add(member)

        self._ticket(department=department)

        self.assertEqual(
            list(OutboundEmail.objects.values_list("to_addr", flat=True)),
            [member.email],
        )

    def test_unassigned_falls_back_to_all_agents_when_no_members(self):
        department = Department.objects.create(name="Empty department")
        inactive = User.objects.create_user(
            "inactive", "inactive@example.com", "pw", role="agent", is_active=False
        )

        self._ticket(department=department)

        self.assertEqual(
            list(OutboundEmail.objects.values_list("to_addr", flat=True)),
            [self.agent.email],
        )
        self.assertFalse(OutboundEmail.objects.filter(to_addr=inactive.email).exists())

    def test_customer_reply_opt_out_suppresses_email(self):
        self.agent.preferences = {"email": {"customer_reply": False}}
        self.agent.save(update_fields=["preferences"])
        ticket = self._ticket(assigned_to=self.agent)

        post_message(ticket, self.customer, "It is still broken.", kind="reply")

        self.assertFalse(OutboundEmail.objects.filter(to_addr=self.agent.email).exists())

    def test_manage_assignment_sends_email(self):
        ticket = self._ticket()
        self.client.force_login(self.admin)

        self.client.post(
            reverse("tickets:ticket_detail", args=[ticket.pk]),
            {
                "action": "manage",
                "assigned_users": str(self.agent.pk),
                "priority": ticket.priority,
                "status": ticket.status,
                "due_at": "",
            },
        )

        self.assertTrue(OutboundEmail.objects.filter(to_addr=self.agent.email).exists())

    def test_unassigned_opt_out_suppresses_email(self):
        department = Department.objects.create(name="Quiet department")
        department.members.add(self.agent)
        self.agent.preferences = {"email": {"unassigned": False}}
        self.agent.save(update_fields=["preferences"])

        self._ticket(department=department)

        self.assertFalse(OutboundEmail.objects.exists())

    def test_a_customer_has_no_such_preferences(self):
        self.client.force_login(self.customer)
        self.assertNotContains(self.client.get(reverse("accounts:profile")), "email_assigned")
        self.client.post(reverse("accounts:profile"), {"email": self.customer.email})
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.preferences, {})

    def test_assigning_yourself_sends_nothing(self):
        ticket = self._ticket()
        self._assign(ticket, self.admin)
        self.client.post(
            reverse("tickets:ticket_detail", args=[self._ticket().pk]),
            {"action": "manage", "assigned_users": f"{self.admin.pk},{self.agent.pk}"},
        )
        self.assertTrue(OutboundEmail.objects.filter(to_addr=self.agent.email).exists())
        self.assertFalse(OutboundEmail.objects.filter(to_addr=self.admin.email).exists())

    def test_a_rule_that_assigns_the_new_ticket_leaves_it_assigned(self):
        AutomationRule.objects.create(
            name="Take", actions=[{"type": "assign", "value": str(self.agent.pk)}]
        )
        self._ticket(department=Department.objects.create(name="Support"))
        subjects = list(OutboundEmail.objects.values_list("subject", flat=True))
        self.assertEqual(len(subjects), 1)
        self.assertIn("You were assigned", subjects[0])

    def test_another_organizations_staff_are_not_told(self):
        beta = Organization.objects.create(name="Beta", slug="beta")
        Inbox.objects.create(name="B", email_address="help@beta.example", organization=beta)
        theirs = User.objects.create_user(
            "theirs", "theirs@beta.example", "pw", role="agent", organization=beta
        )
        department = Department.objects.create(name="Beta support", organization=beta)
        # Left over from before they moved.
        department.members.add(self.agent)
        self._ticket(department=department, organization=beta)
        self.assertEqual(
            list(OutboundEmail.objects.values_list("to_addr", flat=True)), [theirs.email]
        )
