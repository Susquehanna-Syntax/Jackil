"""Scheduled report email: due detection, next-run maths, delivery, and the owner form."""

from datetime import datetime, timedelta
from unittest.mock import patch

from django.core import mail
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.inbox.email_service import process_due
from apps.inbox.models import Inbox, OutboundEmail
from apps.reports import schedule as schedule_module
from apps.reports.models import Report, ReportSchedule
from apps.reports.schedule import next_run, send_due_reports

#: A fixed weekday-ish instant used so slot maths does not drift with the clock.
NOON = timezone.make_aware(datetime(2026, 10, 15, 12, 0))  # a Thursday


def make_agent(username, *, active=True, role="agent"):
    return User.objects.create_user(
        username, f"{username}@x.com", "pw", role=role, is_active=active
    )


def make_report(owner, *, name="Weekly numbers"):
    return Report.objects.create(
        name=name, owner=owner, range_days=30, widgets=[{"kind": "status_mix"}]
    )


def make_schedule(report, owner, *, cadence="daily", weekday=None, hour=7, next_run_at=None):
    return ReportSchedule.objects.create(
        report=report,
        recipients="boss@x.com, ops@x.com",
        cadence=cadence,
        weekday=weekday,
        hour=hour,
        active=True,
        next_run_at=next_run_at,
        created_by=owner,
    )


class SendDueReportsTests(TestCase):
    def setUp(self):
        Inbox.objects.create(name="Desk", email_address="desk@x.com", is_default=True)
        self.owner = make_agent("owner")
        self.report = make_report(self.owner)

    def test_due_schedule_sends_one_email_with_csv(self):
        schedule = make_schedule(self.report, self.owner, hour=9, next_run_at=NOON)

        sent = send_due_reports(now=NOON)

        self.assertEqual(sent, 1, f"send_due_reports returned {sent}")
        self.assertEqual(mail.outbox, [], "sending is the outbox worker's job")
        process_due()
        self.assertEqual([m.to for m in mail.outbox], [["boss@x.com"], ["ops@x.com"]])
        message = mail.outbox[0]
        self.assertEqual(message.from_email, "Desk <desk@x.com>")
        self.assertEqual(OutboundEmail.objects.first().attachments, [], "not kept once sent")

        attachments = [a for a in message.attachments if a[2] == "text/csv"]
        self.assertTrue(attachments, "email should carry a CSV attachment")
        self.assertTrue(attachments[0][0].endswith(".csv"))

        html = [alt for alt in message.alternatives if alt[1] == "text/html"]
        self.assertTrue(html, "email should carry an HTML body")
        self.assertIn(self.report.name, html[0][0])

        schedule.refresh_from_db()
        self.assertEqual(schedule.last_sent_at, NOON)
        self.assertGreater(schedule.next_run_at, NOON, "the slot should have advanced")
        self.assertTrue(schedule.active)

    def test_schedule_not_sent_twice_in_same_slot(self):
        make_schedule(self.report, self.owner, hour=9, next_run_at=NOON)

        first = send_due_reports(now=NOON)
        # Still the same slot: a few minutes later, before the next hour.
        second = send_due_reports(now=NOON + timedelta(minutes=10))

        self.assertEqual(first, 1, "the due slot sends once")
        self.assertEqual(second, 0, "the same slot must not send twice")
        self.assertEqual(OutboundEmail.objects.count(), 2, "one email per recipient and slot")

    def test_next_run_advances_weekly(self):
        # Wednesday, weekly, 07:00. Next Wednesday from a Thursday noon.
        schedule = ReportSchedule(
            report=self.report, recipients="a@x.com", cadence="weekly", weekday=2, hour=7
        )
        first = next_run(schedule, now=NOON)

        self.assertEqual(first.weekday(), 2, f"expected Wednesday, got {first.weekday()}")
        self.assertEqual(first.hour, 7)
        self.assertGreater(first, NOON)

        second = next_run(schedule, now=first)
        self.assertGreater(second, first)
        self.assertEqual(second - first, timedelta(days=7), "weekly advances by a week")

    def test_inactive_owner_deactivates_schedule(self):
        ghost = make_agent("ghost", active=False)
        report = make_report(ghost)
        schedule = make_schedule(report, ghost, hour=9, next_run_at=NOON)

        with self.assertLogs("apps.reports.schedule", level="WARNING") as logged:
            sent = send_due_reports(now=NOON)

        self.assertEqual(sent, 0, "a dead owner sends nothing")
        self.assertFalse(OutboundEmail.objects.exists(), "no email for an inactive owner")
        schedule.refresh_from_db()
        self.assertFalse(schedule.active, "the schedule should be deactivated")
        self.assertTrue(any(str(schedule.pk) in line for line in logged.output))

    def test_no_email_when_owner_role_is_customer(self):
        customer = make_agent("buyer", role="customer")
        report = make_report(customer)
        schedule = make_schedule(report, customer, hour=9, next_run_at=NOON)

        sent = send_due_reports(now=NOON)

        self.assertEqual(sent, 0)
        self.assertFalse(OutboundEmail.objects.exists())
        schedule.refresh_from_db()
        self.assertFalse(schedule.active)

    def test_one_failing_send_does_not_block_the_others(self):
        first = make_schedule(self.report, self.owner, hour=9, next_run_at=NOON)
        second_report = make_report(self.owner, name="Second numbers")
        second = make_schedule(second_report, self.owner, hour=9, next_run_at=NOON)

        real = schedule_module._render_body

        def flaky(schedule):
            if schedule.report == self.report:
                raise RuntimeError("bad report")
            return real(schedule)

        with (
            patch.object(schedule_module, "_render_body", flaky),
            self.assertLogs("apps.reports.schedule", "ERROR"),
        ):
            sent = send_due_reports(now=NOON)

        self.assertEqual(sent, 1, "only the delivered one counts")
        first.refresh_from_db()
        self.assertEqual(first.next_run_at, NOON, "the failed schedule stays due for a retry")
        self.assertIsNone(first.last_sent_at, "a failed send is not a sent one")
        second.refresh_from_db()
        self.assertGreater(second.next_run_at, NOON, "the delivered schedule advanced")

    def test_html_body_escapes_the_report_name(self):
        tricky = make_report(self.owner, name="<script>alert(1)</script>")
        make_schedule(tricky, self.owner, hour=9, next_run_at=NOON)

        send_due_reports(now=NOON)

        html = OutboundEmail.objects.first().html_body
        self.assertIn("&lt;script&gt;", html)
        self.assertNotIn("<script>", html)

    def test_without_an_inbox_the_slot_is_skipped(self):
        Inbox.objects.all().delete()
        schedule = make_schedule(self.report, self.owner, hour=9, next_run_at=NOON)
        with self.assertLogs("apps.reports.schedule", "WARNING"):
            self.assertEqual(send_due_reports(now=NOON), 0)
        schedule.refresh_from_db()
        self.assertIsNone(schedule.last_sent_at)
        self.assertGreater(schedule.next_run_at, NOON)

    def test_a_recipient_who_became_a_customer_gets_nothing(self):
        make_schedule(self.report, self.owner, hour=9, next_run_at=NOON)
        User.objects.create_user("boss", "Boss@x.com", "pw", role="customer")
        send_due_reports(now=NOON)
        self.assertEqual([row.to_addr for row in OutboundEmail.objects.all()], ["ops@x.com"])

    def test_two_cards_with_one_title_keep_both_files(self):
        self.report.widgets = [{"kind": "status_mix"}, {"kind": "status_mix"}]
        self.report.save()
        make_schedule(self.report, self.owner, hour=9, next_run_at=NOON)
        send_due_reports(now=NOON)
        names = [a[0] for a in OutboundEmail.objects.first().attachments]
        self.assertEqual(names, ["01-status-mix.csv", "02-status-mix.csv"])


class ReportScheduleModelTests(TestCase):
    def setUp(self):
        self.owner = make_agent("owner")
        self.report = make_report(self.owner)

    def _schedule(self, **overrides):
        data = {"report": self.report, "recipients": "a@x.com", "cadence": "daily", "hour": 7}
        data.update(overrides)
        return ReportSchedule(created_by=self.owner, **data)

    def test_hour_must_be_a_clock_hour(self):
        for hour in (24, -1, 100):
            with self.subTest(hour=hour):
                with self.assertRaises(ValidationError):
                    self._schedule(hour=hour).full_clean()

    def test_weekday_must_be_a_day_number(self):
        for weekday in (7, -1):
            with self.subTest(weekday=weekday):
                with self.assertRaises(ValidationError):
                    self._schedule(cadence="weekly", weekday=weekday).full_clean()

    def test_in_range_values_are_accepted(self):
        schedule = self._schedule(cadence="weekly", weekday=6, hour=23)
        schedule.full_clean()
        schedule.save()
        self.assertEqual(schedule.hour, 23)


class ScheduleFormTests(TestCase):
    def setUp(self):
        self.owner = make_agent("owner")
        self.report = make_report(self.owner)
        self.client.force_login(self.owner)
        self.url = reverse("reports:report_schedule", args=[self.report.pk])

    def _post(self, url=None, **overrides):
        data = {
            "recipients": "boss@x.com",
            "when": "daily",
            "hour": "7",
            **overrides,
        }
        return self.client.post(url or self.url, data)

    def test_valid_recipient_creates_schedule(self):
        response = self._post()

        self.assertEqual(response.status_code, 302)
        schedule = ReportSchedule.objects.get(report=self.report)
        self.assertEqual(schedule.created_by, self.owner)
        self.assertEqual(schedule.recipients, "boss@x.com")
        self.assertIsNotNone(schedule.next_run_at)

    def test_invalid_recipient_rejected(self):
        before = ReportSchedule.objects.count()

        response = self._post(recipients="boss@x.com, not-an-email")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(ReportSchedule.objects.count(), before, "invalid recipient is refused")

    def test_when_is_every_day_or_a_weekday(self):
        for wrong in ("", "7", "-1", "monthly"):
            self._post(when=wrong)
        self.assertFalse(ReportSchedule.objects.exists())
        self._post(when="2")
        schedule = ReportSchedule.objects.get()
        self.assertEqual((schedule.cadence, schedule.weekday), ("weekly", 2))

    def test_schedule_list_shows_weekly_day_and_hour(self):
        make_schedule(
            self.report, self.owner, cadence="weekly", weekday=2, hour=7, next_run_at=NOON
        )

        body = self.client.get(
            reverse("reports:report_page", args=[self.report.pk])
        ).content.decode()

        self.assertIn("Weekly on Wednesday", body, "a weekly line should name its day")
        self.assertIn("07:00", body, "the fire hour should read as a clock time")

    def test_non_owner_cannot_schedule(self):
        shared = make_report(self.owner, name="Shared numbers")
        shared.shared = True
        shared.save(update_fields=["shared"])
        other = make_agent("other")
        self.client.force_login(other)

        response = self._post(url=reverse("reports:report_schedule", args=[shared.pk]))

        self.assertEqual(response.status_code, 403)
        self.assertEqual(ReportSchedule.objects.count(), 0)

    def test_customers_and_long_lists_are_refused(self):
        User.objects.create_user("cust", "cust@x.com", "pw", role="customer")
        self._post(recipients="boss@x.com, CUST@x.com")
        self._post(recipients=", ".join(f"p{n}@x.com" for n in range(21)))
        self.assertFalse(ReportSchedule.objects.exists())

    def test_the_owner_can_remove_a_schedule_and_nobody_else(self):
        self.report.shared = True
        self.report.save()
        schedule = make_schedule(self.report, self.owner, next_run_at=NOON)
        url = reverse("reports:report_schedule_delete", args=[self.report.pk, schedule.pk])
        self.client.force_login(make_agent("other"))
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertTrue(ReportSchedule.objects.exists())
        self.client.force_login(self.owner)
        page = self.client.get(reverse("reports:report_page", args=[self.report.pk]))
        self.assertContains(page, url)
        self.client.post(url)
        self.assertFalse(ReportSchedule.objects.exists())
