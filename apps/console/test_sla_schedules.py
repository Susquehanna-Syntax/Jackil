from datetime import date

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.sla.models import BusinessSchedule, Holiday, SLAPolicy
from apps.tenancy.models import Organization


class SLAScheduleConsoleTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            "schedule-admin", "schedule@x.com", "pass", role="admin"
        )
        self.client.force_login(self.admin)
        self.organization = Organization.default()
        self.schedule = BusinessSchedule.objects.create(
            name="Office hours",
            organization=self.organization,
            mode="business",
            workday_start="09:00",
            workday_end="17:00",
            workdays="0,1,2,3,4",
            timezone="UTC",
            is_active=False,
        )

    def test_schedule_list_links_to_its_form(self):
        response = self.client.get(reverse("console:sla_schedule_list"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Office hours")
        self.assertContains(response, reverse("console:sla_schedule_edit", args=[self.schedule.pk]))

    def test_schedule_form_saves_pasted_holidays(self):
        response = self.client.post(
            reverse("console:sla_schedule_edit", args=[self.schedule.pk]),
            {
                "name": "Office hours",
                "mode": "business",
                "workday_start": "09:00",
                "workday_end": "17:00",
                "workdays": ["0", "1", "2", "3", "4"],
                "timezone": "UTC",
                "holidays": "2025-01-01,New Year\n2025-01-07,Closed",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            list(
                Holiday.objects.filter(schedule=self.schedule)
                .order_by("date")
                .values_list("date", "name")
            ),
            [(date(2025, 1, 1), "New Year"), (date(2025, 1, 7), "Closed")],
        )

    def test_policy_form_saves_its_schedule(self):
        policy = SLAPolicy.objects.create(name="Acme", organization=self.organization)
        other = BusinessSchedule.objects.create(
            name="Other hours", organization=self.organization, is_active=False
        )

        response = self.client.post(
            reverse("console:sla_policy_edit", args=[policy.pk]),
            {
                "name": "Acme",
                "department": "",
                "schedule": other.pk,
                "warn_at_percent": "75",
                "active": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        policy.refresh_from_db()
        self.assertEqual(policy.schedule, other)

    def post(self, **changes):
        data = {
            "name": "Office hours",
            "mode": "business",
            "workday_start": "08:30",
            "workday_end": "17:00",
            "workdays": ["4", "0"],
            "timezone": "UTC",
        }
        url = reverse("console:sla_schedule_edit", args=[self.schedule.pk])
        return self.client.post(url, data | changes)

    def test_days_and_hours_come_back_as_they_were_saved(self):
        self.assertEqual(self.post().status_code, 302)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.workdays, "0,4")
        page = self.client.get(reverse("console:sla_schedule_edit", args=[self.schedule.pk]))
        self.assertContains(page, 'value="08:30"')
        self.assertContains(page, 'name="workdays" value="4" checked')
        self.assertContains(page, 'name="workdays" value="1">')

    def test_what_makes_no_sense_is_refused(self):
        for wrong in (
            {"workday_end": "08:00"},
            {"workdays": ["7"]},
            {"workdays": []},
            {"holidays": "2025-01-01," + "x" * 101},
            {"holidays": "2025-13-01,x"},
            {"holidays": "2025-01-01,a\n2025-01-01,b"},
        ):
            with self.subTest(wrong=wrong):
                self.assertContains(self.post(**wrong), "field-error")

    def test_a_new_active_schedule_takes_over(self):
        old = BusinessSchedule.objects.create(name="Old", organization=self.organization)
        self.post(is_active="on")
        self.assertEqual(BusinessSchedule.active(self.organization), self.schedule)
        old.refresh_from_db()
        self.assertFalse(old.is_active)
