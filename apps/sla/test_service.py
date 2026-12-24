from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import User
from apps.sla.models import BusinessSchedule, Holiday, SLAPolicy, SLATarget
from apps.sla.service import (
    add_working_minutes,
    apply_sla,
    mark_first_response,
    working_minutes_between,
)
from apps.tickets.models import Ticket

EASTERN = "America/New_York"


def _make_user():
    return User.objects.create_user(username="testuser", password="pass")


def _make_ticket(**kwargs):
    defaults = dict(
        title="Test ticket",
        priority="high",
        status="open",
        created_by=_make_user(),
    )
    defaults.update(kwargs)
    return Ticket.objects.create(**defaults)


class AddWorkingMinutesTests(TestCase):
    # A schedule with no zone of its own means the deployment's, so these
    # UTC-windowed cases pin TIME_ZONE rather than wherever the runner is.
    @override_settings(TIME_ZONE="UTC")
    def test_add_minutes_24_7(self):
        t = timezone.make_aware(datetime(2025, 1, 6, 10, 0))  # Monday
        result = add_working_minutes(t, 120, None)
        self.assertEqual(result, t + timedelta(hours=2))

    @override_settings(TIME_ZONE="UTC")
    def test_add_minutes_business_hours_same_day(self):
        schedule = BusinessSchedule.objects.create(
            name="Business",
            mode="business",
            workday_start=time(9, 0),
            workday_end=time(17, 0),
            workdays="0,1,2,3,4",
            is_active=False,
        )
        start = timezone.make_aware(datetime(2025, 1, 6, 10, 0))  # Monday
        result = add_working_minutes(start, 120, schedule)
        expected = timezone.make_aware(datetime(2025, 1, 6, 12, 0))
        self.assertEqual(result, expected)

    @override_settings(TIME_ZONE="UTC")
    def test_add_minutes_rolls_to_next_day(self):
        schedule = BusinessSchedule.objects.create(
            name="Business",
            mode="business",
            workday_start=time(9, 0),
            workday_end=time(17, 0),
            workdays="0,1,2,3,4",
            is_active=False,
        )
        start = timezone.make_aware(datetime(2025, 1, 6, 16, 0))  # Monday 16:00, only 60 min left
        result = add_working_minutes(start, 120, schedule)
        expected = timezone.make_aware(datetime(2025, 1, 7, 10, 0))  # Tuesday 10:00
        self.assertEqual(result, expected)

    @override_settings(TIME_ZONE="UTC")
    def test_add_minutes_skips_weekend(self):
        schedule = BusinessSchedule.objects.create(
            name="Business",
            mode="business",
            workday_start=time(9, 0),
            workday_end=time(17, 0),
            workdays="0,1,2,3,4",
            is_active=False,
        )
        start = timezone.make_aware(datetime(2025, 1, 10, 16, 0))  # Friday 16:00
        result = add_working_minutes(start, 120, schedule)
        expected = timezone.make_aware(datetime(2025, 1, 13, 10, 0))  # Monday 10:00
        self.assertEqual(result, expected)


def _schedule(name="Business", **kwargs):
    """A business-hours schedule, inactive unless a test opts in — the row 0002
    seeds is the active one. ``timezone`` has no default here: the window means
    nothing without saying whose 09:00 it is."""
    defaults = dict(
        mode="business",
        workday_start=time(9, 0),
        workday_end=time(17, 0),
        workdays="0,1,2,3,4",
        is_active=False,
    )
    defaults.update(kwargs)
    return BusinessSchedule.objects.create(name=name, **defaults)


class HolidayWorkingMinutesTests(TestCase):
    def _holiday(self, schedule, day):
        from apps.sla.models import Holiday

        return Holiday.objects.create(schedule=schedule, date=day, name="Closed")

    def test_holiday_skipped_in_working_minutes(self):
        schedule = _schedule(timezone="UTC")
        holiday = self._holiday(schedule, date(2025, 1, 7))  # Tuesday
        start = datetime(2025, 1, 6, 16, 0, tzinfo=UTC)  # Monday

        result = add_working_minutes(start, 120, schedule, holidays=[holiday.date])

        self.assertEqual(result, datetime(2025, 1, 8, 10, 0, tzinfo=UTC))

    def test_holiday_on_non_workday_is_no_op(self):
        schedule = _schedule(timezone="UTC")
        holiday = self._holiday(schedule, date(2025, 1, 11))  # Saturday
        start = datetime(2025, 1, 10, 16, 0, tzinfo=UTC)  # Friday

        result = add_working_minutes(start, 120, schedule, holidays=[holiday.date])

        self.assertEqual(result, datetime(2025, 1, 13, 10, 0, tzinfo=UTC))

    def test_round_the_clock_stops_for_a_holiday(self):
        schedule = _schedule(timezone="America/New_York", mode="24_7")
        # The clocks go forward on 9 March 2025, so that day has 23 hours.
        start = datetime(2025, 3, 9, 4, 0, tzinfo=UTC)  # Saturday, 23:00 there
        self._holiday(schedule, date(2025, 3, 10))
        for minutes, end in (
            (60, datetime(2025, 3, 9, 5, 0, tzinfo=UTC)),
            (24 * 60, datetime(2025, 3, 10, 4, 0, tzinfo=UTC)),
            (25 * 60, datetime(2025, 3, 11, 5, 0, tzinfo=UTC)),
        ):
            with self.subTest(minutes=minutes):
                due = add_working_minutes(start, minutes, schedule, [date(2025, 3, 10)])
                self.assertEqual(due, end)
                self.assertEqual(working_minutes_between(start, end, schedule), minutes)

    def test_no_holidays_argument_matches_old_behaviour(self):
        schedule = _schedule(timezone="UTC")
        start = datetime(2025, 1, 6, 16, 0, tzinfo=UTC)  # Monday

        self.assertEqual(
            add_working_minutes(start, 120, schedule, holidays=None),
            add_working_minutes(start, 120, schedule),
        )


class AddWorkingMinutesZoneTests(TestCase):
    """The issue's repro: an Eastern desk's "09:00–17:00" applied to UTC
    timestamps reads as 04:00–12:00 in winter, so a ticket opened in the
    afternoon waits until the next morning and its due date lands mid-morning.

    These tests exercise the zone itself, so every instant is a fixed UTC one
    and every expectation is read back in New York — no deployment default can
    move them."""

    def test_minutes_count_inside_the_local_window_not_the_utc_one(self):
        schedule = _schedule(timezone=EASTERN)
        # Monday 18:00 UTC is 13:00 in New York — four working hours left today,
        # where reading the same instant as UTC would leave none.
        start = datetime(2025, 1, 6, 18, 0, tzinfo=UTC)
        result = add_working_minutes(start, 120, schedule)
        local = result.astimezone(ZoneInfo(EASTERN))
        self.assertEqual(local.time(), time(15, 0))
        self.assertEqual(
            local.date(),
            start.astimezone(ZoneInfo(EASTERN)).date(),
            "the clock never waited for the next morning",
        )

    def test_afternoon_ticket_finishes_earlier_than_the_utc_reading(self):
        utc_desk = _schedule(name="UTC", timezone="UTC")
        eastern = _schedule(name="Eastern", timezone=EASTERN)
        # Monday 21:00 UTC: past the UTC window, so the clock waits for Tuesday
        # there; in New York it is 16:00 and an hour of work still remains.
        start = datetime(2025, 1, 6, 21, 0, tzinfo=UTC)
        self.assertLess(
            add_working_minutes(start, 30, eastern),
            add_working_minutes(start, 30, utc_desk),
        )

    def test_due_time_lands_on_the_local_workday_not_the_utc_one(self):
        eastern = _schedule(timezone=EASTERN)
        utc_desk = _schedule(name="UTC", timezone="UTC")
        # Wednesday 17:00 UTC is noon in New York: five working hours left today
        # there, none left where the day ended at 17:00 UTC.
        start = datetime(2025, 1, 8, 17, 0, tzinfo=UTC)
        result = add_working_minutes(start, 300, eastern)
        local = result.astimezone(ZoneInfo(EASTERN))
        self.assertEqual(local.date().isoformat(), "2025-01-08", "same Wednesday")
        self.assertEqual(local.time(), time(17, 0), "at the local close of business")
        self.assertLess(result, add_working_minutes(start, 300, utc_desk))

    def test_weekend_is_the_local_weekend(self):
        schedule = _schedule(timezone=EASTERN)
        # Saturday 16:00 UTC is Saturday 11:00 in New York, so nothing counts
        # until Monday 09:00 local — which is 14:00 UTC.
        start = datetime(2025, 1, 11, 16, 0, tzinfo=UTC)
        result = add_working_minutes(start, 120, schedule)
        self.assertEqual(
            result.astimezone(ZoneInfo(EASTERN)),
            datetime(2025, 1, 13, 11, 0, tzinfo=ZoneInfo(EASTERN)),
        )

    def test_spring_forward_week_keeps_the_local_window(self):
        schedule = _schedule(timezone=EASTERN)
        # Monday 2025-03-10 is 23 hours long in New York; the window is still
        # 09:00–17:00 local.
        start = datetime(2025, 3, 8, 16, 0, tzinfo=UTC)  # Sat 11:00 Eastern
        result = add_working_minutes(start, 480, schedule)
        local = result.astimezone(ZoneInfo(EASTERN))
        self.assertEqual(local.date().isoformat(), "2025-03-10")
        self.assertEqual(local.time(), time(17, 0))

    def test_fall_back_week_keeps_the_local_window(self):
        schedule = _schedule(timezone=EASTERN)
        start = datetime(2025, 10, 25, 16, 0, tzinfo=UTC)  # Sat 12:00 Eastern
        result = add_working_minutes(start, 480, schedule)
        local = result.astimezone(ZoneInfo(EASTERN))
        self.assertEqual(local.date().isoformat(), "2025-10-27")
        self.assertEqual(local.time(), time(17, 0))

    def test_schedule_without_a_usable_zone_falls_back_to_the_deployment_zone(self):
        broken = _schedule(name="Typo", timezone="Mars/Olympus_Mons")
        utc_equivalent = _schedule(name="UTC twin", timezone="UTC")
        start = datetime(2025, 1, 6, 18, 0, tzinfo=UTC)
        with override_settings(TIME_ZONE="UTC"):
            self.assertEqual(
                add_working_minutes(start, 120, broken),
                add_working_minutes(start, 120, utc_equivalent),
            )
        with override_settings(TIME_ZONE=EASTERN):
            eastern_equivalent = _schedule(name="ET twin", timezone=EASTERN)
            self.assertEqual(
                add_working_minutes(start, 120, broken),
                add_working_minutes(start, 120, eastern_equivalent),
            )


class WorkingMinutesBetweenTests(TestCase):
    """Counts the Mon–Fri workday window that falls inside the span; January
    2025 weekdays: 6th and 13th are Mondays, the 10th is a Friday."""

    def _schedule(self):
        # Inactive: ``active()`` picks the seeded 24/7 row, which no test here
        # wants — these call the counter with the schedule directly.
        defaults = dict(
            name="Business",
            mode="business",
            workday_start=time(9, 0),
            workday_end=time(17, 0),
            workdays="0,1,2,3,4",
            is_active=False,
        )
        return BusinessSchedule.objects.create(**defaults)

    def test_elapsed_under_24_7(self):
        start = timezone.make_aware(datetime(2025, 1, 10, 16, 0))  # Fri 16:00
        end = timezone.make_aware(datetime(2025, 1, 13, 9, 0))  # Mon 09:00
        self.assertEqual(working_minutes_between(start, end, None), 65 * 60)

    def test_weekend_hours_do_not_count(self):
        # Friday close → Monday open is entirely outside a Mon–Fri window.
        start = timezone.make_aware(datetime(2025, 1, 10, 17, 0))
        end = timezone.make_aware(datetime(2025, 1, 13, 9, 0))
        self.assertEqual(working_minutes_between(start, end, self._schedule()), 0)

    def test_counts_only_window_minutes(self):
        schedule = self._schedule()
        start = timezone.make_aware(datetime(2025, 1, 6, 9, 0))  # Mon 09:00
        end = timezone.make_aware(datetime(2025, 1, 6, 17, 0))  # Mon 17:00
        self.assertEqual(working_minutes_between(start, end, schedule), 480)

    def test_holiday_is_not_counted(self):
        schedule = self._schedule()
        schedule.timezone = "UTC"
        schedule.save(update_fields=["timezone"])
        Holiday.objects.create(schedule=schedule, date=date(2025, 1, 7), name="Closed")
        start = datetime(2025, 1, 6, 16, 0, tzinfo=UTC)  # Monday
        end = datetime(2025, 1, 8, 10, 0, tzinfo=UTC)  # Wednesday

        self.assertEqual(working_minutes_between(start, end, schedule), 120)

    def test_partial_days_count_only_the_window_overlap(self):
        schedule = self._schedule()
        start_fri = timezone.make_aware(datetime(2025, 1, 10, 16, 0))  # Fri 16:00
        end_mon = timezone.make_aware(datetime(2025, 1, 13, 10, 0))  # Mon 10:00
        self.assertEqual(working_minutes_between(start_fri, end_mon, schedule), 120)

    def test_empty_or_backwards_span_is_zero(self):
        start = timezone.make_aware(datetime(2025, 1, 6, 10, 0))  # Monday
        self.assertEqual(working_minutes_between(start, start, self._schedule()), 0)

    def test_the_window_is_counted_in_the_schedule_zone(self):
        # 09:00-17:00 New York is 14:00-22:00 UTC in January (issue #35).
        schedule = self._schedule()
        schedule.timezone = "America/New_York"
        start = datetime(2025, 1, 6, 12, 0, tzinfo=UTC)  # Mon 07:00 NY
        end = datetime(2025, 1, 6, 15, 0, tzinfo=UTC)  # Mon 10:00 NY
        self.assertEqual(working_minutes_between(start, end, schedule), 60)


class ApplySLATests(TestCase):
    def test_apply_sla_sets_due_times(self):
        SLATarget.objects.update_or_create(
            priority="high",
            defaults={"response_minutes": 120, "resolution_minutes": 480},
        )
        ticket = Ticket(
            title="Test ticket",
            priority="high",
            status="open",
            created_at=timezone.make_aware(datetime(2025, 1, 6, 10, 0)),
        )
        result = apply_sla(ticket, save=False)
        self.assertTrue(result)
        self.assertIsNotNone(ticket.first_response_due)
        self.assertIsNotNone(ticket.resolution_due)
        self.assertGreater(ticket.resolution_due, ticket.first_response_due)

    def test_apply_sla_counts_against_the_active_schedule_zone(self):
        BusinessSchedule.objects.filter(is_active=True).update(is_active=False)
        BusinessSchedule.objects.create(
            name="Active",
            mode="business",
            workday_start=time(9, 0),
            workday_end=time(17, 0),
            workdays="0,1,2,3,4",
            timezone=EASTERN,
            is_active=True,
        )
        SLATarget.objects.update_or_create(
            priority="high",
            defaults={"response_minutes": 120, "resolution_minutes": 480},
        )
        ticket = Ticket(
            title="Schedule test",
            priority="high",
            status="open",
            # Monday 19:30 UTC is 14:30 in New York, leaving 2.5 hours of the
            # workday — so a two-hour target still lands on Monday at 16:30
            # local. Read as UTC, Monday's window closed at 17:00 and this due
            # date would slide to Tuesday morning.
            created_at=datetime(2025, 1, 6, 19, 30, tzinfo=UTC),
        )
        self.assertTrue(apply_sla(ticket, save=False))
        local = ticket.first_response_due.astimezone(ZoneInfo(EASTERN))
        self.assertEqual(local.date().isoformat(), "2025-01-06", "still Monday")
        self.assertEqual(local.time(), time(16, 30))

    def test_apply_sla_uses_policy_schedule_holidays(self):
        BusinessSchedule.objects.filter(is_active=True).update(is_active=False)
        schedule = BusinessSchedule.objects.create(
            name="Policy hours",
            mode="business",
            workday_start=time(9, 0),
            workday_end=time(17, 0),
            workdays="0,1,2,3,4",
            timezone="UTC",
            is_active=False,
        )
        Holiday.objects.create(schedule=schedule, date=date(2025, 1, 7), name="Closed")
        policy = SLAPolicy.objects.get(is_default=True)
        policy.schedule = schedule
        policy.save(update_fields=["schedule"])
        target = policy.targets.get(priority="high")
        target.response_minutes = 120
        target.resolution_minutes = 120
        target.save(update_fields=["response_minutes", "resolution_minutes"])
        ticket = Ticket(
            title="Holiday schedule test",
            priority="high",
            status="open",
            created_at=datetime(2025, 1, 6, 16, 0, tzinfo=UTC),
        )

        self.assertTrue(apply_sla(ticket, save=False))

        self.assertEqual(ticket.first_response_due, datetime(2025, 1, 8, 10, 0, tzinfo=UTC))

    def test_apply_sla_no_target_is_noop(self):
        SLATarget.objects.all().delete()
        ticket = Ticket(
            title="Test ticket",
            priority="high",
            status="open",
            created_at=timezone.make_aware(datetime(2025, 1, 6, 10, 0)),
        )
        result = apply_sla(ticket, save=False)
        self.assertFalse(result)
        self.assertIsNone(ticket.first_response_due)
        self.assertIsNone(ticket.resolution_due)


class ApplySLABankedPauseTests(TestCase):
    """The banked pause credit is working minutes, so under a business-hours
    schedule it must be re-added as working time, not wall-clock time."""

    def setUp(self):
        # The 0002 migration seeds an active 24/7 row; ``active()`` picks the
        # lowest id, so a business-hours schedule only takes effect once that
        # one steps aside.
        BusinessSchedule.objects.filter(is_active=True).update(is_active=False)

    def _business_schedule(self):
        return BusinessSchedule.objects.create(
            name="Business",
            mode="business",
            workday_start=time(9, 0),
            workday_end=time(17, 0),
            workdays="0,1,2,3,4",
            is_active=True,
        )

    def test_small_target_with_banked_pause_stays_in_business_hours(self):
        self._business_schedule()
        SLATarget.objects.update_or_create(
            priority="high",
            defaults={"response_minutes": 60, "resolution_minutes": 60},
        )
        created = timezone.make_aware(datetime(2025, 1, 6, 16, 30))  # Monday 16:30
        ticket = Ticket(
            title="Test ticket",
            priority="high",
            status="open",
            created_at=created,
            sla_paused_seconds=900,  # 15 working minutes banked
        )
        apply_sla(ticket, save=False)
        # 60 + 15 working minutes: 30 of them today (to 17:00), the rest from
        # Tuesday 09:00. A wall-clock add lands Tuesday 00:45 instead.
        self.assertEqual(
            ticket.first_response_due, timezone.make_aware(datetime(2025, 1, 7, 9, 45))
        )
        self.assertEqual(ticket.resolution_due, timezone.make_aware(datetime(2025, 1, 7, 9, 45)))

    def test_banked_pause_spilling_a_workday_shifts_by_working_time(self):
        self._business_schedule()
        SLATarget.objects.update_or_create(
            priority="high",
            defaults={"response_minutes": 120, "resolution_minutes": 480},
        )
        created = timezone.make_aware(datetime(2025, 1, 6, 16, 0))  # Monday 16:00
        ticket = Ticket(
            title="Test ticket",
            priority="high",
            status="open",
            created_at=created,
            sla_paused_seconds=3600,  # 60 working minutes banked
        )
        apply_sla(ticket, save=False)
        # 180 working minutes from Monday 16:00 → Tuesday 11:00. The old
        # wall-clock add gave Wednesday 00:00.
        self.assertEqual(
            ticket.first_response_due, timezone.make_aware(datetime(2025, 1, 7, 11, 0))
        )


class MarkFirstResponseTests(TestCase):
    def test_mark_first_response_idempotent(self):
        ticket = _make_ticket()
        when1 = timezone.make_aware(datetime(2025, 1, 6, 11, 0))
        result1 = mark_first_response(ticket, when=when1)
        self.assertTrue(result1)
        self.assertEqual(ticket.first_responded_at, when1)

        when2 = timezone.make_aware(datetime(2025, 1, 6, 12, 0))
        result2 = mark_first_response(ticket, when=when2)
        self.assertFalse(result2)
        self.assertEqual(ticket.first_responded_at, when1)


class SLASignalTests(TestCase):
    def test_signal_applies_sla_on_create(self):
        SLATarget.objects.update_or_create(
            priority="high",
            defaults={"response_minutes": 120, "resolution_minutes": 480},
        )
        ticket = Ticket.objects.create(
            title="Signal test",
            priority="high",
            status="open",
            created_by=_make_user(),
        )
        self.assertIsNotNone(ticket.first_response_due)
        self.assertIsNotNone(ticket.resolution_due)


class StatusHelpersTests(TestCase):
    def _make_ticket(self, **kwargs):
        defaults = dict(
            title="Status test",
            priority="high",
            status="open",
            created_by=_make_user(),
            response_breached=False,
            resolution_breached=False,
        )
        defaults.update(kwargs)
        return Ticket(**defaults)

    def test_response_status_none(self):
        ticket = self._make_ticket(first_response_due=None)
        from apps.sla.service import response_status

        self.assertEqual(response_status(ticket), "none")

    def test_response_status_open_and_overdue(self):
        from apps.sla.service import response_status

        now = timezone.now()
        ticket = self._make_ticket(
            first_response_due=now + timedelta(hours=2),
            first_responded_at=None,
        )
        self.assertEqual(response_status(ticket, now=now), "open")

        ticket.first_response_due = now - timedelta(hours=1)
        self.assertEqual(response_status(ticket, now=now), "overdue")

    def test_response_status_met_and_breached(self):
        from apps.sla.service import response_status

        ticket = self._make_ticket(
            first_response_due=timezone.make_aware(datetime(2025, 1, 6, 14, 0)),
            first_responded_at=timezone.make_aware(datetime(2025, 1, 6, 11, 0)),
        )
        self.assertEqual(response_status(ticket), "met")

        ticket.first_responded_at = timezone.make_aware(datetime(2025, 1, 6, 15, 0))
        self.assertEqual(response_status(ticket), "breached")

    def test_resolution_status_met_on_close(self):
        from apps.sla.service import resolution_status

        ticket = self._make_ticket(
            status="resolved",
            resolution_due=timezone.make_aware(datetime(2025, 1, 6, 14, 0)),
            closed_at=timezone.make_aware(datetime(2025, 1, 6, 11, 0)),
        )
        self.assertEqual(resolution_status(ticket), "met")

        ticket.closed_at = timezone.make_aware(datetime(2025, 1, 6, 15, 0))
        self.assertEqual(resolution_status(ticket), "breached")


class BreachFlaggingTests(TestCase):
    def test_check_and_flag_sets_breach_booleans(self):
        from apps.sla.service import check_and_flag_breaches

        user = User.objects.create_user(username="breach_test", password="pass")
        ticket = Ticket(
            title="Breach test",
            priority="high",
            status="open",
            created_by=user,
            response_breached=False,
            resolution_breached=False,
        )
        ticket.save()
        ticket.first_response_due = timezone.make_aware(datetime(2025, 1, 6, 10, 0))
        ticket.save(update_fields=["first_response_due"])

        now = timezone.make_aware(datetime(2025, 1, 6, 14, 0))
        newly = check_and_flag_breaches(ticket, now=now)
        self.assertIn("response", newly)
        ticket.refresh_from_db()
        self.assertTrue(ticket.response_breached)

        # Second call returns [] (already flagged)
        newly2 = check_and_flag_breaches(ticket, now=now)
        self.assertEqual(newly2, [])


class FirstAgentReplyTests(TestCase):
    def test_first_agent_reply_marks_response(self):
        from apps.tickets.services import post_message

        now = timezone.now()
        ticket = Ticket.objects.create(
            title="Agent reply test",
            priority="high",
            status="open",
            created_by=_make_user(),
            first_response_due=now + timedelta(hours=1),
            first_responded_at=None,
        )
        agent = User.objects.create_user(username="agent_user", role="agent")
        post_message(ticket, agent, "hi", kind="reply")
        ticket.refresh_from_db()
        self.assertIsNotNone(ticket.first_responded_at)

        # A customer reply should NOT mark it again
        customer = User.objects.create_user(username="cust", role="customer")
        post_message(ticket, customer, "thanks", kind="reply")
        ticket.refresh_from_db()
        # first_responded_at should remain the original (idempotent)


class PauseResumeTests(TestCase):
    def _business_schedule(self):
        # The 0002 migration seeds an active 24/7 row and ``active()`` picks
        # the lowest id, so a business-hours schedule only takes effect once
        # that one steps aside.
        BusinessSchedule.objects.filter(is_active=True).update(is_active=False)
        return BusinessSchedule.objects.create(
            name="Business",
            mode="business",
            workday_start=time(9, 0),
            workday_end=time(17, 0),
            workdays="0,1,2,3,4",
            is_active=True,
        )

    def _paused_ticket(self, **kwargs):
        now = timezone.now()
        defaults = dict(
            title="Pause test",
            priority="high",
            status="open",
            created_by=_make_user(),
            first_response_due=now + timedelta(hours=1),
            resolution_due=now + timedelta(hours=4),
            first_responded_at=None,
        )
        defaults.update(kwargs)
        ticket = Ticket.objects.create(**defaults)
        # The on-create hook recomputes the due dates from the SLA target;
        # pin them so the tests below start from known instants.
        for field in ("first_response_due", "resolution_due"):
            if defaults.get(field) is not None:
                setattr(ticket, field, defaults[field])
        ticket.save(update_fields=["first_response_due", "resolution_due"])
        return ticket

    def test_pause_freezes_clock_no_false_overdue(self):
        from apps.sla.service import pause_sla, response_status

        ticket = self._paused_ticket()
        paused_at = ticket.first_response_due - timedelta(minutes=10)
        pause_sla(ticket, when=paused_at)
        self.assertIsNotNone(ticket.sla_paused_at)
        # An hour past the due date, but the frozen clock keeps it "open".
        later = ticket.first_response_due + timedelta(hours=1)
        self.assertEqual(response_status(ticket, now=later), "open")

    def test_resume_shifts_due_dates_and_banks_time(self):
        from apps.sla.service import pause_sla, resume_sla

        due = timezone.now().replace(hour=9, minute=30, second=0, microsecond=0)
        ticket = self._paused_ticket(
            first_response_due=due, resolution_due=due + timedelta(hours=3)
        )
        original_response_due = ticket.first_response_due
        original_resolution_due = ticket.resolution_due
        # Anchor the two-hour span to a 09:30–11:30 window so it is fully
        # working time even when "today" falls outside Mon–Fri.
        pause_sla(ticket, when=due)
        resume_at = due + timedelta(hours=2)
        resume_sla(ticket, when=resume_at)
        self.assertIsNone(ticket.sla_paused_at)
        self.assertEqual(ticket.sla_paused_seconds, 2 * 3600)
        self.assertEqual(ticket.first_response_due, original_response_due + timedelta(hours=2))
        self.assertEqual(ticket.resolution_due, original_resolution_due + timedelta(hours=2))

    def test_resume_without_pause_is_noop(self):
        from apps.sla.service import resume_sla

        ticket = self._paused_ticket()
        self.assertFalse(resume_sla(ticket))

    def test_status_change_signal_pauses_and_resumes(self):
        """open → pending pauses; pending → open resumes and banks the span."""
        from apps.tickets.events import ticket_status_changed

        ticket = self._paused_ticket()
        original_resolution_due = ticket.resolution_due
        ticket_status_changed.send(sender=Ticket, ticket=ticket, actor=None, new_status="pending")
        ticket.refresh_from_db()
        self.assertIsNotNone(ticket.sla_paused_at)
        ticket_status_changed.send(sender=Ticket, ticket=ticket, actor=None, new_status="open")
        ticket.refresh_from_db()
        # The pause was released (span is ~0s in-test; real banking is covered
        # by test_resume_shifts_due_dates_and_banks_time).
        self.assertIsNone(ticket.sla_paused_at)
        self.assertGreaterEqual(ticket.sla_paused_seconds, 0)
        self.assertGreaterEqual(ticket.resolution_due, original_resolution_due)

    def test_weekend_pause_extends_due_dates_by_working_time_only(self):
        """The issue's repro: paused Friday 16:00, resumed Monday 09:00. Only
        the working minutes in that span may move the due dates."""
        from apps.sla.service import pause_sla, resume_sla

        self._business_schedule()
        due = timezone.make_aware(datetime(2025, 1, 13, 10, 0))  # Monday 10:00
        ticket = self._paused_ticket(
            first_response_due=due,
            resolution_due=timezone.make_aware(datetime(2025, 1, 14, 10, 0)),
        )
        pause_sla(ticket, when=timezone.make_aware(datetime(2025, 1, 10, 17, 0)))  # Fri close
        resume_sla(ticket, when=timezone.make_aware(datetime(2025, 1, 13, 9, 0)))  # Mon open
        self.assertEqual(ticket.sla_paused_seconds, 0)
        self.assertEqual(ticket.first_response_due, due)
        self.assertEqual(ticket.resolution_due, timezone.make_aware(datetime(2025, 1, 14, 10, 0)))

    def test_weekend_pause_banked_seconds_are_the_working_minutes(self):
        """Same weekend pause that does overlap a workday window banks only the
        minutes inside it — not the ~65 hours of wall clock."""
        from apps.sla.service import pause_sla, resume_sla

        self._business_schedule()
        due = timezone.make_aware(datetime(2025, 1, 14, 11, 0))  # Tuesday 11:00
        ticket = self._paused_ticket(first_response_due=due, resolution_due=None)
        pause_sla(ticket, when=timezone.make_aware(datetime(2025, 1, 10, 16, 0)))  # Fri 16:00
        resume_sla(ticket, when=timezone.make_aware(datetime(2025, 1, 13, 10, 0)))  # Mon 10:00
        # Two working hours (Fri 16–17 and Mon 9–10), not the 66 wall hours.
        self.assertEqual(ticket.sla_paused_seconds, 2 * 3600)

    def test_pause_inside_working_hours_extends_by_that_much(self):
        from apps.sla.service import pause_sla, resume_sla

        self._business_schedule()
        due = timezone.make_aware(datetime(2025, 1, 6, 11, 0))  # Monday 11:00
        ticket = self._paused_ticket(
            first_response_due=due,
            resolution_due=timezone.make_aware(datetime(2025, 1, 7, 11, 0)),
        )
        pause_sla(ticket, when=timezone.make_aware(datetime(2025, 1, 6, 9, 30)))
        resume_sla(ticket, when=timezone.make_aware(datetime(2025, 1, 6, 10, 30)))
        self.assertEqual(ticket.sla_paused_seconds, 3600)
        self.assertEqual(
            ticket.first_response_due, timezone.make_aware(datetime(2025, 1, 6, 12, 0))
        )
        self.assertEqual(ticket.resolution_due, timezone.make_aware(datetime(2025, 1, 7, 12, 0)))

    def test_pause_after_close_resumes_at_the_next_open(self):
        """A pause that starts after close and ends mid-workday extends by the
        working minutes before the resume — the morning's first half hour."""
        from apps.sla.service import pause_sla, resume_sla

        self._business_schedule()
        due = timezone.make_aware(datetime(2025, 1, 7, 11, 0))  # Tue 11:00
        ticket = self._paused_ticket(first_response_due=due, resolution_due=None)
        pause_sla(ticket, when=timezone.make_aware(datetime(2025, 1, 6, 17, 0)))  # Mon close
        resume_sla(ticket, when=timezone.make_aware(datetime(2025, 1, 7, 9, 30)))  # Tue 09:30
        self.assertEqual(ticket.sla_paused_seconds, 30 * 60)
        self.assertEqual(
            ticket.first_response_due, timezone.make_aware(datetime(2025, 1, 7, 11, 30))
        )

    def test_resume_after_a_later_pause_instant_still_extends(self):
        """The span is measured from the pause instant, not bounded by now()."""
        from apps.sla.service import working_minutes_between

        schedule = self._business_schedule()
        paused_at = timezone.make_aware(datetime(2025, 1, 6, 17, 0))
        resume_at = timezone.make_aware(datetime(2025, 1, 7, 9, 30))
        self.assertEqual(working_minutes_between(paused_at, resume_at, schedule), 30)


class PriorityRecalcTests(TestCase):
    def test_priority_change_recomputes_due_dates(self):
        from apps.sla.service import apply_sla

        SLATarget.objects.update_or_create(
            priority="low",
            defaults={"response_minutes": 480, "resolution_minutes": 2880},
        )
        SLATarget.objects.update_or_create(
            priority="critical",
            defaults={"response_minutes": 30, "resolution_minutes": 120},
        )
        created = timezone.make_aware(datetime(2025, 1, 6, 10, 0))
        ticket = Ticket.objects.create(
            title="Recalc test", priority="low", status="open", created_by=_make_user()
        )
        Ticket.objects.filter(pk=ticket.pk).update(created_at=created)
        ticket.refresh_from_db()
        apply_sla(ticket)
        low_due = ticket.first_response_due
        # Escalate to critical → tighter target → sooner due date.
        ticket.priority = "critical"
        apply_sla(ticket)
        self.assertLess(ticket.first_response_due, low_due)
        self.assertEqual(ticket.first_response_due, created + timedelta(minutes=30))

    def test_priority_recalc_keeps_banked_pause(self):
        from apps.sla.service import apply_sla

        SLATarget.objects.update_or_create(
            priority="high",
            defaults={"response_minutes": 120, "resolution_minutes": 480},
        )
        created = timezone.make_aware(datetime(2025, 1, 6, 10, 0))
        ticket = Ticket.objects.create(
            title="Bank test", priority="high", status="open", created_by=_make_user()
        )
        Ticket.objects.filter(pk=ticket.pk).update(created_at=created, sla_paused_seconds=3600)
        ticket.refresh_from_db()
        apply_sla(ticket)
        # 120-min target + 1h banked pause = 3h after creation.
        self.assertEqual(
            ticket.first_response_due, created + timedelta(minutes=120) + timedelta(hours=1)
        )


class EscalationTests(TestCase):
    def test_escalate_bumps_priority_on_resolution_breach(self):
        from apps.sla.service import escalate

        now = timezone.now()
        ticket = Ticket.objects.create(
            title="Escalation test",
            priority="high",
            status="open",
            created_by=_make_user(),
            resolution_due=now - timedelta(hours=1),
            resolution_breached=False,
        )
        escalate(ticket, ["resolution"])
        ticket.refresh_from_db()
        self.assertEqual(ticket.priority, "critical")

        # Verify system events were recorded
        from apps.tickets.models import TicketMessage

        messages = TicketMessage.objects.filter(ticket=ticket, kind="system")
        breach_msg = messages.filter(body="SLA resolution target breached").exists()
        self.assertTrue(breach_msg)
        escal_msg = messages.filter(
            body="Auto-escalated priority high → critical (SLA breach)"
        ).exists()
        self.assertTrue(escal_msg)


class CheckSlaCommandTests(TestCase):
    def test_command_names_the_breaching_ticket_by_key(self):
        from io import StringIO

        from django.core.management import call_command

        ticket = _make_ticket(title="Late reply")
        self.assertRegex(ticket.key, r"^TKT-\d+$")
        ticket.first_response_due = timezone.now() - timedelta(hours=5)
        ticket.save(update_fields=["first_response_due"])

        out = StringIO()
        call_command("check_sla", stdout=out)
        printed = out.getvalue()
        self.assertIn(f"{ticket.key} Late reply", printed)
        self.assertNotIn(f"#{ticket.pk} Late reply", printed)
