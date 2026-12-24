from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db import IntegrityError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.tickets.models import Ticket
from apps.timetracking.models import BillingRate, TimeEntry


class TimerTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.other_agent = User.objects.create_user(
            username="agent2", password="pass", role="agent"
        )
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.customer)
        self.other_ticket = Ticket.objects.create(
            title="T2", description="D", created_by=self.customer
        )
        BillingRate.objects.create(
            user=self.agent, hourly_rate=Decimal("50.00"), effective_from=date(2026, 1, 1)
        )

    def start_url(self, ticket):
        return reverse("timetracking:timer-start", args=[ticket.pk])

    def stop_url(self, entry):
        return reverse("timetracking:timer-stop", args=[entry.pk])

    def running_entry(self, user, ticket, started_at=None):
        return TimeEntry.objects.create(
            ticket=ticket,
            user=user,
            entry_date=timezone.localdate(),
            minutes=0,
            started_at=started_at or timezone.now(),
        )

    def test_start_creates_running_entry(self):
        self.client.force_login(self.agent)
        response = self.client.post(self.start_url(self.ticket))
        self.assertEqual(response.status_code, 302)
        entry = TimeEntry.objects.get()
        self.assertEqual(entry.user, self.agent)
        self.assertEqual(entry.ticket, self.ticket)
        self.assertIsNotNone(entry.started_at)
        self.assertIsNone(entry.ended_at)
        self.assertEqual(entry.minutes, 0)
        self.assertEqual(entry.hourly_rate, Decimal("50.00"))

    def test_second_start_refused_while_running(self):
        self.client.force_login(self.agent)
        self.client.post(self.start_url(self.ticket))
        response = self.client.post(self.start_url(self.other_ticket))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(TimeEntry.objects.filter(ended_at__isnull=True).count(), 1)
        self.assertFalse(TimeEntry.objects.filter(ticket=self.other_ticket).exists())

    def test_start_race_returns_friendly_refusal_not_500(self):
        # Simulate the check passing while another request already holds the
        # running timer, so the database constraint is what refuses it.
        self.running_entry(self.agent, self.ticket)
        self.client.force_login(self.agent)
        with patch("apps.timetracking.views._running_entry", return_value=None):
            response = self.client.post(self.start_url(self.other_ticket), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(TimeEntry.objects.filter(ended_at__isnull=True).count(), 1)
        messages = [str(m) for m in response.context["messages"]]
        self.assertTrue(any("already have a timer running" in m for m in messages))

    def test_customer_cannot_start_timer(self):
        self.client.force_login(self.customer)
        response = self.client.post(self.start_url(self.ticket))
        self.assertEqual(response.status_code, 403)
        self.assertFalse(TimeEntry.objects.exists())

    def test_start_and_stop_require_post(self):
        self.client.force_login(self.agent)
        self.assertEqual(self.client.get(self.start_url(self.ticket)).status_code, 405)
        entry = self.running_entry(self.agent, self.ticket)
        self.assertEqual(self.client.get(self.stop_url(entry)).status_code, 405)
        self.assertIsNone(TimeEntry.objects.get(pk=entry.pk).ended_at)

    def test_stop_sets_minutes_minimum_one(self):
        entry = self.running_entry(self.agent, self.ticket)
        self.client.force_login(self.agent)
        response = self.client.post(self.stop_url(entry))
        self.assertEqual(response.status_code, 302)
        entry.refresh_from_db()
        self.assertIsNotNone(entry.ended_at)
        self.assertEqual(entry.minutes, 1)
        self.assertEqual(entry.hourly_rate, Decimal("50.00"))

    def test_stop_rounds_elapsed_minutes_up(self):
        started = timezone.now() - timedelta(minutes=61, seconds=5)
        entry = self.running_entry(self.agent, self.ticket, started_at=started)
        self.client.force_login(self.agent)
        self.client.post(self.stop_url(entry))
        entry.refresh_from_db()
        self.assertEqual(entry.minutes, 62)

    def test_manual_entries_are_not_running_timers(self):
        # Manual entries leave started_at and ended_at null; they must not
        # count against the one-running-timer constraint.
        for minutes in (30, 45):
            TimeEntry.objects.create(
                ticket=self.ticket, user=self.agent, entry_date=date(2026, 6, 1), minutes=minutes
            )
        self.assertEqual(TimeEntry.objects.filter(user=self.agent).count(), 2)
        self.client.force_login(self.agent)
        self.client.post(self.start_url(self.ticket))
        self.assertEqual(
            TimeEntry.objects.filter(user=self.agent, started_at__isnull=False).count(), 1
        )

    def test_db_constraint_blocks_second_running_timer(self):
        self.running_entry(self.agent, self.ticket)
        with self.assertRaises(IntegrityError):
            self.running_entry(self.agent, self.other_ticket)

    def test_stop_by_other_user_refused(self):
        entry = self.running_entry(self.agent, self.ticket)
        self.client.force_login(self.other_agent)
        response = self.client.post(self.stop_url(entry))
        self.assertEqual(response.status_code, 403)
        entry.refresh_from_db()
        self.assertIsNone(entry.ended_at)

    def test_ticket_page_shows_running_timer_elapsed_from_server(self):
        entry = self.running_entry(
            self.agent, self.ticket, started_at=timezone.now() - timedelta(hours=2)
        )
        self.client.force_login(self.agent)
        response = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Running for")
        self.assertContains(response, "2\u00a0hours")  # timesince joins with a no-break space
        self.assertContains(response, self.stop_url(entry))
        self.assertEqual(response.context["running_timer"], entry)

    def test_ticket_page_offers_start_when_idle(self):
        self.client.force_login(self.agent)
        response = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertIsNone(response.context["running_timer"])
        self.assertContains(response, self.start_url(self.ticket))
