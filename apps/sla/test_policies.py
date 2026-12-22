from datetime import datetime, time

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Department, User
from apps.sla.models import BusinessSchedule, SLAPolicy, SLATarget
from apps.sla.service import (
    applicable_policy,
    applicable_schedule,
    applicable_target,
    apply_sla,
    pause_sla,
    resume_sla,
)
from apps.tenancy.models import Organization
from apps.tickets.models import Ticket


def _make_user():
    return User.objects.create_user("agent", "agent@x.com", "pw", role="agent")


def _make_policy(name, **kwargs):
    return SLAPolicy.objects.create(name=name, **kwargs)


def _make_target(policy, priority="high", response=120, resolution=480):
    target, _ = SLATarget.objects.update_or_create(
        policy=policy,
        priority=priority,
        defaults={"response_minutes": response, "resolution_minutes": resolution},
    )
    return target


class SLAPolicyMatchingTests(TestCase):
    """Policy resolution: the department's, then the organization's, then the
    organization's default."""

    def setUp(self):
        self.default = SLAPolicy.objects.get(is_default=True)
        self.user = _make_user()
        self.org = Organization.objects.create(name="Acme", slug="acme", ticket_key_prefix="ACME")
        self.dept = Department.objects.create(name="Billing", organization=self.org)

    def _ticket(self, **kwargs):
        defaults = dict(
            title="Policy test",
            priority="high",
            status="open",
            created_by=self.user,
        )
        defaults.update(kwargs)
        return Ticket.objects.create(**defaults)

    def test_org_and_department_policy_wins(self):
        org_dept = _make_policy("Acme Billing", organization=self.org, department=self.dept)
        _make_policy("Acme", organization=self.org)
        _make_target(self.default, response=120)
        _make_target(org_dept, response=15)

        ticket = self._ticket(organization=self.org, department=self.dept)
        self.assertEqual(applicable_policy(ticket), org_dept)
        self.assertEqual(applicable_target(ticket).response_minutes, 15)

    def test_department_policy_wins_over_default(self):
        dept_only = _make_policy("Billing dept", organization=self.org, department=self.dept)
        _make_target(self.default, response=120)
        _make_target(dept_only, response=30)

        ticket = self._ticket(organization=self.org, department=self.dept)
        self.assertEqual(applicable_policy(ticket), dept_only)
        self.assertEqual(applicable_target(ticket).response_minutes, 30)

    def test_default_policy_used_when_no_match(self):
        _make_target(self.default, response=120)
        inactive = _make_policy("Nights", active=False)
        _make_target(inactive, response=5)
        nightshift = Department.objects.create(name="Nightshift")
        for ticket in (self._ticket(), self._ticket(department=nightshift)):
            self.assertEqual(applicable_policy(ticket), self.default)
            self.assertEqual(applicable_target(ticket).response_minutes, 120)

    def test_each_organization_has_a_default_of_its_own(self):
        _make_target(self.default, response=77)
        ticket = self._ticket(organization=self.org)
        own = applicable_policy(ticket)
        self.assertEqual((own.organization, own.is_default), (self.org, True))
        # It starts as a copy, and from then on neither changes the other.
        self.assertEqual(applicable_target(ticket).response_minutes, 77)
        self.assertEqual(set(own.targets.values_list("organization", flat=True)), {self.org.pk})
        _make_target(own, response=5)
        self.assertEqual(applicable_target(self._ticket()).response_minutes, 77)
        self.assertEqual(applicable_policy(ticket), own)
        self.assertEqual(SLAPolicy.objects.count(), 2)

    def test_a_policy_never_covers_another_organization(self):
        dept = Department.objects.create(name="Billing")
        _make_policy("Ours", department=dept)
        _make_policy("Everyone here")
        ticket = self._ticket(organization=self.org, department=self.dept)
        self.assertEqual(applicable_policy(ticket), SLAPolicy.default(self.org))

    def test_a_schedule_never_covers_another_organization(self):
        ours = BusinessSchedule.objects.create(name="Beta", organization=self.org)
        self.assertEqual(applicable_schedule(self._ticket(organization=self.org)), ours)
        self.assertNotEqual(applicable_schedule(self._ticket()), ours)

    def test_policy_schedule_cannot_cross_organizations(self):
        other = Organization.objects.create(name="Beta", slug="beta", ticket_key_prefix="BET")
        foreign = BusinessSchedule.objects.create(name="Foreign", organization=other)
        own = BusinessSchedule.objects.create(
            name="Own active", organization=self.org, is_active=True
        )
        _make_policy("Mixed schedule", organization=self.org, schedule=foreign)

        ticket = self._ticket(organization=self.org)

        self.assertEqual(applicable_schedule(ticket), own)

    def test_only_one_default_policy(self):
        self.assertEqual(SLAPolicy.objects.filter(is_default=True).count(), 1)
        # Claiming the fallback takes it from whoever held it last.
        claimer = _make_policy("Acme", is_default=True)
        self.default.refresh_from_db()
        self.assertFalse(self.default.is_default)
        self.assertEqual(SLAPolicy.objects.filter(is_default=True).count(), 1)
        # The index backstops writes that bypass save().
        with transaction.atomic():
            with self.assertRaises(IntegrityError):
                SLAPolicy.objects.filter(pk=self.default.pk).update(is_default=True)
        self.assertEqual(SLAPolicy.objects.filter(is_default=True).count(), 1)
        self.assertEqual(SLAPolicy.objects.get(is_default=True).pk, claimer.pk)

    def test_migration_moves_global_targets_to_default_policy(self):
        # 0002 seeded one target per priority before policies existed; the
        # policy migration hangs them all off the Default policy.
        default = SLAPolicy.objects.get(is_default=True)
        self.assertEqual(default.name, "Default")
        self.assertTrue(default.active)
        targets = list(SLATarget.objects.all())
        self.assertEqual({t.priority for t in targets}, {"critical", "high", "medium", "low"})
        for target in targets:
            self.assertEqual(target.policy_id, default.pk)
        self.assertIsNone(SLATarget.objects.filter(policy__isnull=True).first())

    def test_unsetting_the_last_default_is_rejected(self):
        # While no other policy holds the fallback, dropping it from the only
        # default would leave every unscoped ticket with no policy at all.
        self.default.is_default = False
        with self.assertRaises(ValidationError):
            self.default.full_clean()
        # Handing the fallback to another policy first makes the edit legal.
        _make_policy("Acme", is_default=True)
        self.default.refresh_from_db()
        self.assertFalse(self.default.is_default)
        self.default.full_clean()

    def test_department_must_belong_to_policy_organization(self):
        other = Organization.objects.create(name="Beta", slug="beta", ticket_key_prefix="BET")
        foreign = Department.objects.create(name="Beta Desk", organization=other)
        policy = SLAPolicy(name="Mixed", organization=self.org, department=foreign)
        with self.assertRaises(ValidationError):
            policy.full_clean()
        policy.department = self.dept
        policy.full_clean()

    def test_the_default_stays_active_and_a_scope_has_one_active_policy(self):
        self.default.active = False
        with self.assertRaises(ValidationError):
            self.default.full_clean()
        _make_policy("Acme", organization=self.org)
        twin = SLAPolicy(name="Acme again", organization=self.org)
        with self.assertRaises(ValidationError):
            twin.full_clean()
        twin.active = False
        twin.full_clean()

    def test_a_default_with_a_scope_still_covers_everyone_else(self):
        self.default.department = Department.objects.create(name="Payroll")
        self.default.save()
        self.assertEqual(applicable_policy(self._ticket()), self.default)
        whole = _make_policy("Acme")
        self.assertEqual(applicable_policy(self._ticket()), whole)

    def test_moving_a_ticket_to_another_department_applies_its_policy(self):
        dept = Department.objects.create(name="Payroll")
        _make_target(_make_policy("Payroll", department=dept), response=30)
        ticket = self._ticket()
        apply_sla(ticket)
        before = ticket.first_response_due
        self.client.force_login(self.user)
        url = reverse("tickets:ticket_edit", args=[ticket.pk])
        data = {"title": "x", "status": "open", "priority": "high", "department": dept.pk}
        self.client.post(url, data)
        ticket.refresh_from_db()
        self.assertEqual((before - ticket.first_response_due).total_seconds(), 90 * 60)
        # A closed ticket keeps the deadline it was judged by.
        Ticket.objects.filter(pk=ticket.pk).update(status="closed")
        self.client.post(url, {**data, "status": "closed", "department": ""})
        due = ticket.first_response_due
        ticket.refresh_from_db()
        self.assertEqual((ticket.department_id, ticket.first_response_due), (None, due))


class SLAPolicyDefaultHandoverTests(TransactionTestCase):
    # The demotion and the INSERT must commit together; TestCase's outer
    # atomic would hide a failed handover behind its savepoint.
    def setUp(self):
        self.default, _ = SLAPolicy.objects.get_or_create(
            is_default=True, defaults={"name": "Handover"}
        )

    def test_failed_claiming_save_keeps_previous_default(self):
        # A save that takes the fallback but then fails (bad column, crash
        # before the INSERT) must not leave the instance with no default.
        claimer = SLAPolicy(name=None, is_default=True)
        with self.assertRaises(IntegrityError):
            claimer.save()
        self.default.refresh_from_db()
        self.assertTrue(self.default.is_default)
        self.assertEqual(SLAPolicy.objects.filter(is_default=True).count(), 1)


class SLAPolicyMigrationTests(TransactionTestCase):
    # Rewinding migrations runs SQLite DDL, which cannot happen inside a
    # TestCase's outer transaction (same constraint as tenancy's BackfillTests).
    PRE_POLICY = [("sla", "0006_organization_required")]

    def _post_teardown(self):
        # TransactionTestCase flushes seeded rows after each test. Restore the
        # migration state and default organization for later test modules.
        super()._post_teardown()
        self._migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
        Organization.default()

    def _migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor

    def test_seeded_targets_move_to_default_policy_and_reverse_restores(self):
        self._migrate(self.PRE_POLICY)
        old_apps = MigrationExecutor(connection).loader.project_state(self.PRE_POLICY).apps
        OldTarget = old_apps.get_model("sla", "SLATarget")
        # Other TransactionTestCases flush the seeded rows away, so re-create
        # the pre-policy state (0002's one target per priority) by hand.
        OldTarget.objects.all().delete()
        for priority, response, resolution in [
            ("critical", 60, 240),
            ("high", 120, 480),
            ("medium", 240, 1440),
            ("low", 480, 2880),
        ]:
            OldTarget.objects.create(
                priority=priority, response_minutes=response, resolution_minutes=resolution
            )
        seeded_ids = set(OldTarget.objects.values_list("id", flat=True))
        self.assertEqual(len(seeded_ids), 4)

        self._migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
        default = SLAPolicy.objects.get(is_default=True)
        self.assertEqual(default.name, "Default")
        migrated = SLATarget.objects.filter(pk__in=seeded_ids)
        self.assertEqual(migrated.count(), len(seeded_ids))
        self.assertFalse(migrated.exclude(policy=default).exists())

        # The migration reverses cleanly and can be applied again afterwards.
        self._migrate(self.PRE_POLICY)
        self._migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
        self.assertFalse(SLATarget.objects.filter(policy__isnull=True).exists())

    def test_policies_without_an_organization_get_one(self):
        shared = [("sla", "0007_sla_policies")]
        self._migrate(shared)
        old_apps = MigrationExecutor(connection).loader.project_state(shared).apps
        OldPolicy = old_apps.get_model("sla", "SLAPolicy")
        OldPolicy.objects.all().delete()
        organizations = old_apps.get_model("tenancy", "Organization").objects
        home = organizations.filter(is_default=True).first() or organizations.create(
            name="Home", slug="home", ticket_key_prefix="HOM", is_default=True
        )
        acme = organizations.create(name="Acme", slug="acme", ticket_key_prefix="ACME")
        desk = old_apps.get_model("accounts", "Department").objects.create(
            name="Desk", organization=acme
        )
        OldPolicy.objects.create(name="Default", is_default=True)
        OldPolicy.objects.create(name="Desk", department=desk)
        OldPolicy.objects.create(name="Covers nothing")
        self._migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
        self.assertEqual(
            set(SLAPolicy.objects.values_list("name", "organization", "active")),
            {
                ("Default", home.pk, True),
                ("Desk", acme.pk, True),
                ("Covers nothing", home.pk, False),
            },
        )


class SLAPolicyScheduleTests(TestCase):
    def test_policy_schedule_used_when_set(self):
        schedule = BusinessSchedule.objects.create(
            name="Acme hours",
            mode="business",
            workday_start=time(9, 0),
            workday_end=time(17, 0),
            workdays="0,1,2,3,4",
            is_active=False,
        )
        default = SLAPolicy.objects.get(is_default=True)
        default.schedule = schedule
        default.save(update_fields=["schedule"])
        _make_target(default, priority="high", response=120, resolution=480)

        ticket = Ticket(
            title="Policy schedule",
            priority="high",
            status="open",
            created_at=timezone.make_aware(datetime(2025, 1, 10, 16, 0)),  # Friday 16:00
        )
        self.assertTrue(apply_sla(ticket, save=False))
        # 120 business minutes from Friday 16:00 lands on Monday 10:00.
        self.assertEqual(
            ticket.first_response_due, timezone.make_aware(datetime(2025, 1, 13, 10, 0))
        )

    def test_a_pause_is_counted_on_the_policy_schedule(self):
        default = SLAPolicy.objects.get(is_default=True)
        default.schedule = BusinessSchedule.objects.create(
            name="Office", mode="business", is_active=False
        )
        default.save()
        due = timezone.make_aware(datetime(2025, 1, 10, 16, 0))  # Friday
        ticket = Ticket.objects.create(title="Paused", created_by=_make_user())
        # After the create, which sets deadlines of its own.
        ticket.first_response_due = due
        ticket.save()
        pause_sla(ticket, when=timezone.make_aware(datetime(2025, 1, 10, 15, 0)))
        resume_sla(ticket, when=timezone.make_aware(datetime(2025, 1, 13, 9, 0)))
        # Two office hours passed; the weekend is not credited.
        self.assertEqual(
            ticket.first_response_due, timezone.make_aware(datetime(2025, 1, 13, 10, 0))
        )
