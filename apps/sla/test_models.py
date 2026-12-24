"""The timezone column: where a schedule's zone comes from."""

from unittest import mock

from django.test import TestCase, override_settings

from apps.sla.models import BusinessSchedule, default_timezone


class ScheduleTimezoneDefaultTests(TestCase):
    def test_default_is_the_deployment_zone(self):
        with override_settings(TIME_ZONE="America/Chicago"):
            self.assertEqual(default_timezone(), "America/Chicago")

    def test_new_schedule_row_takes_the_deployment_zone(self):
        with override_settings(TIME_ZONE="Europe/Berlin"):
            schedule = BusinessSchedule.objects.create(name="Berlin desk")
            schedule.refresh_from_db()
            self.assertEqual(schedule.timezone, "Europe/Berlin")

    @override_settings(TIME_ZONE="UTC")
    def test_field_default_is_a_callable_so_rows_follow_the_setting(self):
        # A literal default would be frozen into migration 0003 and backfill
        # every existing deployment with it; a callable is resolved per row.
        field = BusinessSchedule._meta.get_field("timezone")
        self.assertTrue(callable(field.default))


class ScheduleZoneTests(TestCase):
    def _schedule(self, name):
        return BusinessSchedule.objects.create(name=f"s-{name}", timezone=name)

    def test_zone_names_the_stored_iana_zone(self):
        self.assertEqual(str(self._schedule("Europe/Berlin").zone()), "Europe/Berlin")

    def test_unknown_zone_falls_back_to_the_deployment_zone(self):
        schedule = self._schedule("Mars/Olympus_Mons")
        with mock.patch("apps.sla.models.default_timezone", return_value="America/Chicago"):
            self.assertEqual(str(schedule.zone()), "America/Chicago")

    def test_blank_zone_falls_back_to_the_deployment_zone(self):
        schedule = self._schedule("America/Denver")
        BusinessSchedule.objects.filter(pk=schedule.pk).update(timezone="")
        schedule.refresh_from_db()
        with mock.patch("apps.sla.models.default_timezone", return_value="America/Chicago"):
            self.assertEqual(str(schedule.zone()), "America/Chicago")
