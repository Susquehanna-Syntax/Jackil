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
                "workdays": "0,1,2,3,4",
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
                "active": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        policy.refresh_from_db()
        self.assertEqual(policy.schedule, other)
