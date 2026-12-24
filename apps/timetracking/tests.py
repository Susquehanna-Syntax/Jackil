from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.tickets.models import Ticket
from apps.timetracking.models import BillingRate, TimeEntry


def make_ticket(customer):
    return Ticket.objects.create(title="T", description="D", created_by=customer)


class BillingRateTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.ticket = make_ticket(self.customer)

    def test_rate_for_picks_newest_effective_rate(self):
        BillingRate.objects.create(
            user=self.agent, hourly_rate=Decimal("40.00"), effective_from=date(2026, 1, 1)
        )
        BillingRate.objects.create(
            user=self.agent, hourly_rate=Decimal("60.00"), effective_from=date(2026, 3, 1)
        )
        self.assertEqual(
            BillingRate.rate_for(self.agent, date(2026, 2, 1)).hourly_rate, Decimal("40.00")
        )
        self.assertEqual(
            BillingRate.rate_for(self.agent, date(2026, 3, 1)).hourly_rate, Decimal("60.00")
        )
        self.assertEqual(
            BillingRate.rate_for(self.agent, date(2026, 12, 1)).hourly_rate, Decimal("60.00")
        )
        self.assertIsNone(BillingRate.rate_for(self.agent, date(2025, 12, 31)))
        self.assertIsNone(BillingRate.rate_for(self.customer, date(2026, 12, 1)))

    def test_rate_snapshot_taken_at_save(self):
        rate = BillingRate.objects.create(
            user=self.agent, hourly_rate=Decimal("50.00"), effective_from=date(2026, 1, 1)
        )
        entry = TimeEntry.objects.create(
            ticket=self.ticket, user=self.agent, entry_date=date(2026, 6, 1), minutes=60
        )
        self.assertEqual(entry.hourly_rate, Decimal("50.00"))
        # A later rate change never alters the entry's snapshot.
        rate.hourly_rate = Decimal("75.00")
        rate.save()
        entry.refresh_from_db()
        self.assertEqual(entry.hourly_rate, Decimal("50.00"))
        # An explicitly given rate wins over the snapshot lookup.
        given = TimeEntry.objects.create(
            ticket=self.ticket,
            user=self.agent,
            entry_date=date(2026, 6, 2),
            minutes=30,
            hourly_rate=Decimal("10.00"),
        )
        self.assertEqual(given.hourly_rate, Decimal("10.00"))


class TimeEntryAmountTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.ticket = make_ticket(self.customer)

    def test_amount_zero_when_not_billable(self):
        entry = TimeEntry.objects.create(
            ticket=self.ticket,
            user=self.agent,
            entry_date=date(2026, 6, 1),
            minutes=60,
            billable=False,
            hourly_rate=Decimal("50.00"),
        )
        self.assertEqual(entry.amount, Decimal("0.00"))

    def test_amount_rounds_to_cents(self):
        entry = TimeEntry.objects.create(
            ticket=self.ticket,
            user=self.agent,
            entry_date=date(2026, 6, 1),
            minutes=7,
            hourly_rate=Decimal("10.00"),
        )
        # 7/60 * 10 = 1.1666... -> 1.17
        self.assertEqual(entry.amount, Decimal("1.17"))
        entry.hourly_rate = None
        self.assertEqual(entry.amount, Decimal("0.00"))


class TimeEntryValidationTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.ticket = make_ticket(self.customer)

    def test_minutes_bounds(self):
        for minutes in (1, 1440):
            TimeEntry(
                ticket=self.ticket, user=self.agent, entry_date=date(2026, 6, 1), minutes=minutes
            ).full_clean()
        for minutes in (0, 1441):
            entry = TimeEntry(
                ticket=self.ticket,
                user=self.agent,
                entry_date=date(2026, 6, 1),
                minutes=minutes,
            )
            with self.assertRaises(ValidationError):
                entry.full_clean()


class TicketTimeViewTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.other_agent = User.objects.create_user(
            username="agent2", password="pass", role="agent"
        )
        self.admin = User.objects.create_user(username="boss", password="pass", role="admin")
        self.ticket = make_ticket(self.customer)
        BillingRate.objects.create(
            user=self.agent, hourly_rate=Decimal("50.00"), effective_from=date(2026, 1, 1)
        )

    def add_url(self):
        return reverse("timetracking:ticket-time-add", args=[self.ticket.pk])

    def delete_url(self, entry):
        return reverse("timetracking:ticket-time-delete", args=[entry.pk])

    def test_ticket_page_form_defaults_to_today(self):
        self.client.force_login(self.agent)
        response = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["time_form"]["entry_date"].value(), timezone.localdate())

    def test_customer_cannot_log_time(self):
        self.client.force_login(self.customer)
        response = self.client.post(
            self.add_url(), {"entry_date": "2026-06-01", "minutes": 30, "billable": "on"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(TimeEntry.objects.count(), 0)

    def test_agent_logs_time_on_ticket(self):
        self.client.force_login(self.agent)
        response = self.client.post(
            self.add_url(),
            {"entry_date": "2026-06-01", "minutes": 30, "billable": "on", "note": "worked"},
        )
        self.assertEqual(response.status_code, 302)
        entry = TimeEntry.objects.get()
        self.assertEqual(entry.user, self.agent)
        self.assertEqual(entry.ticket, self.ticket)
        self.assertEqual(entry.minutes, 30)
        self.assertTrue(entry.billable)
        self.assertEqual(entry.hourly_rate, Decimal("50.00"))

    def test_only_owner_or_admin_can_delete_entry(self):
        entry = TimeEntry.objects.create(
            ticket=self.ticket, user=self.agent, entry_date=date(2026, 6, 1), minutes=30
        )
        self.client.force_login(self.other_agent)
        self.assertEqual(self.client.post(self.delete_url(entry)).status_code, 403)
        self.assertTrue(TimeEntry.objects.filter(pk=entry.pk).exists())
        # Owner may delete their own entry.
        self.client.force_login(self.agent)
        self.assertEqual(self.client.post(self.delete_url(entry)).status_code, 302)
        # Admin may delete anyone's.
        entry2 = TimeEntry.objects.create(
            ticket=self.ticket, user=self.agent, entry_date=date(2026, 6, 2), minutes=15
        )
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(self.delete_url(entry2)).status_code, 302)
        self.assertFalse(TimeEntry.objects.filter(pk=entry2.pk).exists())

    def test_urls_404_when_feature_off(self):
        entry = TimeEntry.objects.create(
            ticket=self.ticket, user=self.agent, entry_date=date(2026, 6, 1), minutes=30
        )
        self.client.force_login(self.agent)
        with patch("apps.timetracking.views.feature_enabled", return_value=False):
            response = self.client.post(
                self.add_url(), {"entry_date": "2026-06-01", "minutes": 30, "billable": "on"}
            )
            self.assertEqual(response.status_code, 404)
            response = self.client.post(self.delete_url(entry))
            self.assertEqual(response.status_code, 404)
        self.assertTrue(TimeEntry.objects.filter(pk=entry.pk).exists())
