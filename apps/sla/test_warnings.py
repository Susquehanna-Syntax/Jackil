"""The warning before a target is missed, and the hours of a policy (#48)."""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Department, User
from apps.inbox.models import Inbox, OutboundEmail
from apps.notifications.models import Notification
from apps.sla.models import BusinessSchedule, SLAPolicy
from apps.sla.service import (
    allowance_usage,
    apply_sla,
    check_warnings,
    pause_sla,
    resume_sla,
    warn,
)
from apps.tenancy.models import Organization
from apps.tickets.models import Ticket, TicketMessage
from apps.timetracking.models import TimeEntry

MONDAY = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)


class WarningCase(TestCase):
    def setUp(self):
        self.home = Organization.default()
        self.policy = SLAPolicy.default(self.home)
        # Four hours to answer, eight to resolve.
        self.policy.targets.update(response_minutes=240, resolution_minutes=480)
        self.support = Department.objects.create(name="Support", organization=self.home)
        Inbox.objects.create(
            name="Help", email_address="help@us.example", active=True, organization=self.home
        )
        self.ann = self.staff("ann")
        self.bob = self.staff("bob")

    def staff(self, name, **fields):
        fields = {"role": "agent", "organization": self.home} | fields
        return User.objects.create_user(name, f"{name}@us.example", "x", **fields)

    def ticket(self, created=MONDAY, **fields):
        ticket = Ticket.objects.create(title="Printer", priority="high", **fields)
        Ticket.objects.filter(pk=ticket.pk).update(created_at=created)
        ticket.refresh_from_db()
        apply_sla(ticket)
        Notification.objects.all().delete()
        OutboundEmail.objects.all().delete()
        return ticket

    def told(self):
        noted = Notification.objects.values_list("recipient__username", flat=True)
        mailed = OutboundEmail.objects.values_list("to_addr", flat=True)
        self.assertEqual(sorted(f"{name}@us.example" for name in noted), sorted(mailed))
        return sorted(noted)


def after(hours, minutes=0):
    return MONDAY + timedelta(hours=hours, minutes=minutes)


class WhenTests(WarningCase):
    def test_once_for_each_target(self):
        ticket = self.ticket()
        self.assertEqual(check_warnings(ticket, after(2, 59)), {})
        self.assertEqual(check_warnings(ticket, after(3)), {"response": 75})
        self.assertEqual(check_warnings(ticket, after(3, 30)), {})
        self.assertEqual(check_warnings(ticket, after(6)), {"resolution": 75})
        ticket.refresh_from_db()
        self.assertTrue(ticket.response_warned and ticket.resolution_warned)
        self.assertEqual(check_warnings(ticket, after(7)), {})

    def test_not_after_the_answer_or_the_deadline(self):
        ticket = self.ticket()
        self.assertEqual(check_warnings(ticket, after(9)), {})
        ticket.first_responded_at = after(1)
        self.assertEqual(check_warnings(ticket, after(3, 30)), {})

    def test_the_policy_says_when_or_never(self):
        ticket = self.ticket()
        SLAPolicy.objects.update(warn_at_percent=100)
        self.assertEqual(check_warnings(ticket, after(4)), {})
        SLAPolicy.objects.update(warn_at_percent=50)
        self.assertEqual(check_warnings(ticket, after(4)), {"response": 100, "resolution": 50})

    def test_a_pause_does_not_count(self):
        ticket = self.ticket()
        pause_sla(ticket, after(1))
        self.assertEqual(check_warnings(ticket, after(3, 30)), {})
        resume_sla(ticket, after(11))
        self.assertEqual(check_warnings(ticket, after(12, 59)), {})
        self.assertEqual(check_warnings(ticket, after(13)), {"response": 75})

    def test_only_working_hours_count(self):
        BusinessSchedule.objects.update(is_active=False)
        BusinessSchedule.objects.create(
            organization=self.home,
            mode="business",
            workday_start=time(9),
            workday_end=time(17),
            timezone="UTC",
        )
        # Friday 15:00: two hours that day, two on Monday.
        ticket = self.ticket(created=datetime(2026, 3, 6, 15, tzinfo=UTC))
        monday = datetime(2026, 3, 9, 9, tzinfo=UTC)
        self.assertEqual(check_warnings(ticket, monday + timedelta(minutes=59)), {})
        self.assertEqual(check_warnings(ticket, monday + timedelta(hours=1)), {"response": 75})


class WhoTests(WarningCase):
    def test_those_who_have_the_ticket(self):
        ticket = self.ticket(assigned_to=self.ann, department=self.support)
        self.support.members.add(self.staff("cy"))
        BusinessSchedule.objects.update(timezone="Asia/Tokyo")
        ticket.assigned_users.set([self.ann, self.bob])
        warn(ticket, after(3))
        self.assertEqual(self.told(), ["ann", "bob"])
        note = TicketMessage.objects.get(ticket=ticket, kind="system")
        self.assertEqual((note.body, note.is_public), ("SLA response target 75% used", False))
        email = OutboundEmail.objects.first()
        self.assertEqual(email.subject, f"[{ticket.key}] An SLA target is near: Printer")
        self.assertIn(
            "The response target is 75% used. Due: 02 March 2026, 22:00 (Asia/Tokyo)", email.body
        )
        self.assertIn(reverse("tickets:ticket_detail", args=[ticket.pk]), email.body)

    def test_else_the_members_of_its_department(self):
        self.support.members.add(self.ann, self.staff("gone", is_active=False))
        warn(self.ticket(department=self.support), after(3))
        self.assertEqual(self.told(), ["ann"])

    def test_else_nobody(self):
        ticket = self.ticket()
        self.assertEqual(warn(ticket, after(3)), {"response": 75})
        self.assertEqual(self.told(), [])

    def test_not_somebody_who_no_longer_works_here(self):
        other = Organization.objects.create(name="Other", slug="other", ticket_key_prefix="OTH")
        ticket = self.ticket(assigned_to=self.ann)
        User.objects.filter(pk=self.ann.pk).update(organization=other)
        self.ann.memberships.all().delete()
        warn(ticket, after(3))
        self.assertEqual(self.told(), [])

    def test_email_can_be_turned_off(self):
        self.ann.preferences = {"email": {"sla_warning": False}}
        self.ann.save()
        warn(self.ticket(assigned_to=self.ann), after(3))
        self.assertEqual(Notification.objects.count(), 1)
        self.assertFalse(OutboundEmail.objects.exists())


class CommandTests(WarningCase):
    def run_check(self, *options):
        out = StringIO()
        call_command("check_sla", *options, stdout=out)
        return out.getvalue()

    def test_it_warns(self):
        now = timezone.now()
        ticket = self.ticket(created=now - timedelta(hours=3, minutes=30), assigned_to=self.ann)
        waiting = self.ticket(
            created=now - timedelta(hours=3, minutes=30), assigned_to=self.ann, status="pending"
        )
        self.assertIn(f"{ticket.key} Printer — near: response", self.run_check())
        self.assertEqual(self.told(), ["ann"])
        waiting.refresh_from_db()
        self.assertFalse(waiting.response_warned)
        self.assertNotIn("near", self.run_check())

    def test_a_dry_run_changes_nothing(self):
        now = timezone.now()
        near = self.ticket(created=now - timedelta(hours=3, minutes=30), assigned_to=self.ann)
        late = self.ticket(created=now - timedelta(hours=30))
        out = self.run_check("--dry-run")
        self.assertIn(f"{near.key} Printer — near", out)
        self.assertIn(f"{late.key} Printer — breached: response, resolution", out)
        near.refresh_from_db()
        late.refresh_from_db()
        self.assertFalse(near.response_warned or late.response_breached)
        self.assertEqual(self.told(), [])
        self.run_check()
        late.refresh_from_db()
        self.assertEqual(late.priority, "critical")


class AllowanceTests(WarningCase):
    DAY = date(2026, 3, 15)

    def setUp(self):
        super().setUp()
        self.policy.monthly_hours_allowance = Decimal("10")
        self.policy.save()

    def log(self, minutes, ticket=None, **fields):
        fields = {"entry_date": self.DAY, "user": self.ann} | fields
        return TimeEntry.objects.create(ticket=ticket or self.ticket(), minutes=minutes, **fields)

    def usage(self, policy=None):
        return allowance_usage(policy or self.policy, self.DAY)

    def test_billable_time_of_the_month(self):
        self.log(400)
        self.log(50, self.ticket(department=self.support), entry_date=date(2026, 3, 1))
        self.log(500, billable=False)
        self.log(500, entry_date=date(2026, 2, 28))
        self.log(500, entry_date=date(2025, 3, 15))
        used = self.usage()
        self.assertEqual((used["used"], used["percent"]), (Decimal("7.50"), 75))
        self.assertTrue(used["near"])

    def test_each_policy_has_its_own_tickets(self):
        theirs = SLAPolicy.objects.create(
            name="Support", department=self.support, organization=self.home
        )
        other = Organization.objects.create(name="Other", slug="other", ticket_key_prefix="OTH")
        self.log(60)
        self.log(120, self.ticket(department=self.support))
        self.log(300, self.ticket(organization=other))
        self.assertEqual(self.usage()["used"], 1)
        used = self.usage(theirs)
        self.assertEqual((used["used"], used["percent"], used["near"]), (2, None, False))

    def test_the_policy_page(self):
        admin = self.staff("boss", role="admin")
        self.client.force_login(admin)
        self.log(400, entry_date=timezone.localdate())
        url = reverse("console:sla_policy_edit", args=[self.policy.pk])
        page = self.client.get(url)
        self.assertContains(page, "6.67 of 10.00 hours used this month (66%).")
        self.assertNotContains(page, "nearly used up")
        self.log(50, entry_date=timezone.localdate())
        self.assertContains(self.client.get(url), "nearly used up")
        self.log(200, entry_date=timezone.localdate())
        self.assertContains(self.client.get(url), "hours are used up")

        data = {"name": "Default", "is_default": "on", "active": "on"}
        page = self.client.post(
            url, data | {"warn_at_percent": "101", "monthly_hours_allowance": "0"}
        )
        self.assertEqual(
            set(page.context["form"].errors), {"warn_at_percent", "monthly_hours_allowance"}
        )
        self.client.post(url, data | {"warn_at_percent": "60", "monthly_hours_allowance": ""})
        self.policy.refresh_from_db()
        self.assertEqual(
            (self.policy.warn_at_percent, self.policy.monthly_hours_allowance), (60, None)
        )
        self.assertNotContains(self.client.get(url), "used this month")
        self.assertContains(self.client.get(reverse("console:sla_policy_create")), "Warn at")
