from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.sla.models import BusinessSchedule, SLAPolicy, SLATarget
from apps.tenancy.models import Organization


class SlaSettingsPinnedTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(
            "sla-settings-admin", "sla-settings-admin@x.com", "pw", role="admin"
        )
        self.client.force_login(self.admin)
        self.organization = Organization.default()
        self.policy = SLAPolicy.default(self.organization)
        self.target = self.policy.targets.first()
        if self.target is None:
            self.target = SLATarget.objects.create(
                policy=self.policy, organization=self.organization, priority="high"
            )
        self.schedule = BusinessSchedule.objects.create(
            name="Pinned schedule",
            organization=self.organization,
            mode="business",
            workday_start="09:00",
            workday_end="17:00",
            workdays="0,1",
            timezone="UTC",
            is_active=True,
        )
        self.policy.schedule = self.schedule
        self.policy.save()

    def post(self, data=None, *, policy=True):
        if policy:
            url = reverse("console:sla_policy_targets", args=[self.policy.pk])
        else:
            url = reverse("console:sla_settings")
        return self.client.post(url, data or {})

    def test_post_updates_targets_and_schedule_with_the_same_values(self):
        response = self.post(
            {
                f"response_{self.target.priority}": "7",
                f"resolution_{self.target.priority}": "9",
                f"active_{self.target.priority}": "on",
                "mode": "24_7",
                "workday_start": "08:30",
                "workday_end": "18:00",
                "workdays": ["4", "0", "bad"],
                "timezone": "America/New_York",
            }
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("console:sla_policy_targets", args=[self.policy.pk]))
        self.target.refresh_from_db()
        self.schedule.refresh_from_db()
        self.assertEqual(self.target.response_minutes, 7)
        self.assertEqual(self.target.resolution_minutes, 9)
        self.assertTrue(self.target.active)
        self.assertEqual(self.schedule.mode, "24_7")
        self.assertEqual(self.schedule.workday_start.strftime("%H:%M"), "08:30")
        self.assertEqual(self.schedule.workday_end.strftime("%H:%M"), "18:00")
        self.assertEqual(self.schedule.workdays, "4,0")
        self.assertEqual(self.schedule.timezone, "America/New_York")
        self.assertIn(
            "SLA policies updated.", [str(m) for m in get_messages(response.wsgi_request)]
        )

    def test_invalid_numbers_and_empty_schedule_fields_keep_existing_values(self):
        old_response = self.target.response_minutes
        old_resolution = self.target.resolution_minutes
        response = self.post(
            {
                f"response_{self.target.priority}": "not-a-number",
                f"resolution_{self.target.priority}": "",
                "workday_start": "",
                "workday_end": "",
                "workdays": [],
                "timezone": "",
            }
        )
        self.assertEqual(response.status_code, 302)
        self.target.refresh_from_db()
        self.schedule.refresh_from_db()
        self.assertEqual(self.target.response_minutes, old_response)
        self.assertEqual(self.target.resolution_minutes, old_resolution)
        self.assertFalse(self.target.active)
        self.assertEqual(self.schedule.mode, "business")
        self.assertEqual(self.schedule.workday_start.strftime("%H:%M"), "09:00")
        self.assertEqual(self.schedule.workday_end.strftime("%H:%M"), "17:00")
        self.assertEqual(self.schedule.workdays, "0,1")
        self.assertEqual(self.schedule.timezone, "UTC")

    def test_unknown_timezone_keeps_the_zone_and_reports_the_exact_error(self):
        response = self.post({"timezone": "Mars/Olympus_Mons"})
        self.assertEqual(response.status_code, 302)
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.timezone, "UTC")
        self.assertIn(
            "Unknown time zone 'Mars/Olympus_Mons'; kept UTC.",
            [str(m) for m in get_messages(response.wsgi_request)],
        )

    def test_missing_schedule_is_created_for_the_organization(self):
        self.policy.schedule = None
        self.policy.save()
        BusinessSchedule.objects.filter(organization=self.organization).delete()
        response = self.client.get(reverse("console:sla_settings"))
        self.assertEqual(response.status_code, 200)
        schedule = BusinessSchedule.objects.get(organization=self.organization)
        self.assertEqual(schedule.name, "Default schedule")
        self.assertEqual(response.context["schedule"], schedule)

    def test_foreign_policy_schedule_falls_back_to_an_own_schedule(self):
        foreign_org = Organization.objects.create(
            name="Foreign SLA", slug="foreign-sla", ticket_key_prefix="F"
        )
        foreign = BusinessSchedule.objects.create(
            name="Foreign schedule", organization=foreign_org, is_active=True
        )
        self.policy.schedule = foreign
        self.policy.save()
        BusinessSchedule.objects.filter(organization=self.organization).delete()
        response = self.client.get(reverse("console:sla_policy_targets", args=[self.policy.pk]))
        self.assertEqual(response.status_code, 200)
        schedule = response.context["schedule"]
        self.assertEqual(schedule.organization, self.organization)
        self.assertNotEqual(schedule, foreign)
