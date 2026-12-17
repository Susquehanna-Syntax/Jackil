import json
from unittest import mock

from django.db import IntegrityError, transaction
from django.test import TestCase

from apps.accounts.models import User
from apps.api.models import ApiKey
from apps.sla.models import SLATarget
from apps.tickets.events import ticket_priority_changed, ticket_status_changed
from apps.tickets.models import Ticket
from apps.tickets.services import change_status_and_priority


class StatusServiceTest(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.ticket = Ticket.objects.create(
            title="T", description="D", created_by=self.agent, priority="medium"
        )

    def test_status_change_records_event_and_sets_closed_at(self):
        status_changed, priority_changed = change_status_and_priority(
            self.ticket, self.agent, status="closed"
        )
        self.ticket.refresh_from_db()
        self.assertEqual((status_changed, priority_changed), (True, False))
        self.assertEqual(self.ticket.status, "closed")
        self.assertIsNotNone(self.ticket.closed_at)
        self.assertTrue(
            self.ticket.messages.filter(
                kind="system", body="Status changed from Open to Closed."
            ).exists()
        )

    def test_status_change_sends_signal_after_the_save(self):
        seen = {}

        def receiver(sender, **kwargs):
            kwargs["ticket"].refresh_from_db()
            seen.update(kwargs)

        ticket_status_changed.connect(receiver)
        self.addCleanup(ticket_status_changed.disconnect, receiver)
        change_status_and_priority(self.ticket, self.agent, status="resolved")

        self.assertEqual(seen["new_status"], "resolved")
        self.assertEqual(seen["ticket"], self.ticket)
        self.assertEqual(seen["actor"], self.agent)
        # The send happens after save(): the receiver sees the new status.
        self.assertEqual(seen["ticket"].status, "resolved")

    def test_repeated_service_call_with_same_status_keeps_closed_at(self):
        change_status_and_priority(self.ticket, self.agent, status="closed")
        self.ticket.refresh_from_db()
        first_closed_at = self.ticket.closed_at

        status_changed, _ = change_status_and_priority(self.ticket, self.agent, status="closed")
        self.ticket.refresh_from_db()
        self.assertFalse(status_changed)
        self.assertEqual(self.ticket.closed_at, first_closed_at)

    def test_reopen_clears_closed_at(self):
        change_status_and_priority(self.ticket, self.agent, status="resolved")
        change_status_and_priority(self.ticket, self.agent, status="open")
        self.ticket.refresh_from_db()
        self.assertIsNone(self.ticket.closed_at)

    def test_resolved_to_closed_keeps_closed_at(self):
        change_status_and_priority(self.ticket, self.agent, status="resolved")
        self.ticket.refresh_from_db()
        first_closed_at = self.ticket.closed_at

        change_status_and_priority(self.ticket, self.agent, status="closed")
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "closed")
        self.assertEqual(self.ticket.closed_at, first_closed_at)

    def test_bad_status_raises_and_saves_nothing(self):
        with self.assertRaises(ValueError) as ctx:
            change_status_and_priority(self.ticket, self.agent, status="bogus")
        self.assertIn("bogus", str(ctx.exception))

        self.ticket.title = "edited in the same request"
        with self.assertRaises(ValueError):
            change_status_and_priority(self.ticket, self.agent, status="closed", priority="nope")
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "open")
        self.assertEqual(self.ticket.priority, "medium")
        self.assertIsNone(self.ticket.closed_at)
        self.assertFalse(self.ticket.messages.filter(kind="system").exists())

    def test_priority_change_sends_signal_with_old_and_new(self):
        with mock.patch("apps.sla.service.apply_sla") as apply_sla:
            status_changed, priority_changed = change_status_and_priority(
                self.ticket, self.agent, priority="critical"
            )
        self.assertEqual((status_changed, priority_changed), (False, True))

        with mock.patch.object(ticket_priority_changed, "send") as send:
            change_status_and_priority(self.ticket, self.agent, priority="low")
        _, kwargs = send.call_args
        self.assertEqual(kwargs["old_priority"], "critical")
        self.assertEqual(kwargs["new_priority"], "low")
        # SLA's receiver recomputes the due dates from the new priority.
        apply_sla.assert_called_once()
        self.assertTrue(
            self.ticket.messages.filter(
                kind="system", body="Priority changed from Critical to Low."
            ).exists()
        )

    def test_no_change_when_values_already_current(self):
        status_changed, priority_changed = change_status_and_priority(
            self.ticket, self.agent, status="open", priority="medium"
        )
        self.assertEqual((status_changed, priority_changed), (False, False))
        self.assertFalse(self.ticket.messages.filter(kind="system").exists())


class EditTicketViewStatusTest(TestCase):
    def setUp(self):
        SLATarget.objects.update_or_create(
            priority="medium", defaults={"response_minutes": 120, "resolution_minutes": 480}
        )
        self.admin = User.objects.create_user(username="admin", password="pass", role="admin")
        self.client.force_login(self.admin)
        self.ticket = Ticket.objects.create(
            title="T", description="D", created_by=self.admin, priority="medium"
        )

    def _post_edit(self, **overrides):
        data = {
            "title": self.ticket.title,
            "description": self.ticket.description,
            "status": self.ticket.status,
            "priority": self.ticket.priority,
            "tags": "",
        }
        data.update(overrides)
        return self.client.post(f"/tickets/{self.ticket.pk}/edit/", data)

    def test_edit_to_pending_pauses_the_sla_clock(self):
        r = self._post_edit(status="pending")
        self.assertEqual(r.status_code, 302)

        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "pending")
        self.assertIsNotNone(self.ticket.sla_paused_at)
        self.assertTrue(
            self.ticket.messages.filter(
                kind="system", body="Status changed from Open to Pending."
            ).exists()
        )

    def test_edit_keeping_a_closed_ticket_closed_keeps_closed_at(self):
        self.ticket.status = "closed"
        self.ticket.closed_at = None
        change_status_and_priority(self.ticket, self.admin, status="open")
        change_status_and_priority(self.ticket, self.admin, status="closed")
        self.ticket.refresh_from_db()
        before = self.ticket.closed_at

        r = self._post_edit(title="Retitled")
        self.assertEqual(r.status_code, 302)

        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.title, "Retitled")
        self.assertEqual(self.ticket.closed_at, before)

    def test_edit_with_bad_status_is_refused_and_not_saved(self):
        r = self._post_edit(status="bogus", title="Retitled")
        self.assertEqual(r.status_code, 400)

        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "open")
        self.assertEqual(self.ticket.title, "T")
        self.assertFalse(self.ticket.messages.filter(kind="system").exists())

    def test_manage_with_bad_priority_is_refused_and_not_saved(self):
        r = self.client.post(
            f"/tickets/{self.ticket.pk}/",
            {"action": "manage", "status": "pending", "priority": "urgent!!"},
        )
        self.assertEqual(r.status_code, 302)

        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "open")
        self.assertEqual(self.ticket.priority, "medium")


class TicketApiStatusTest(TestCase):
    def setUp(self):
        SLATarget.objects.update_or_create(
            priority="medium", defaults={"response_minutes": 120, "resolution_minutes": 480}
        )
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.key = ApiKey.objects.create(name="test", user=self.agent)
        self.ticket = Ticket.objects.create(
            title="T", description="D", created_by=self.agent, priority="medium"
        )

    def _patch(self, payload):
        return self.client.patch(
            f"/api/v1/tickets/{self.ticket.id}/",
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Api-Key {self.key.raw_key}",
        )

    def test_api_status_change_pauses_the_sla_clock(self):
        r = self._patch({"status": "pending"})
        self.assertEqual(r.status_code, 200)

        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "pending")
        self.assertIsNotNone(self.ticket.sla_paused_at)
        self.assertTrue(
            self.ticket.messages.filter(
                kind="system", body="Status changed from Open to Pending."
            ).exists()
        )

    def test_api_priority_change_recomputes_sla_and_records_event(self):
        with mock.patch("apps.sla.service.apply_sla") as apply_sla:
            r = self._patch({"priority": "critical"})
        self.assertEqual(r.status_code, 200)

        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.priority, "critical")
        apply_sla.assert_called_once()
        self.assertTrue(
            self.ticket.messages.filter(
                kind="system", body="Priority changed from Medium to Critical."
            ).exists()
        )

    def test_api_bad_status_is_400_and_not_saved(self):
        r = self._patch({"status": "bogus"})
        self.assertEqual(r.status_code, 400)

        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, "open")


class StatusPriorityDbConstraintTest(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.agent)

    def test_raw_update_with_bad_status_is_refused(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Ticket.objects.filter(pk=self.ticket.pk).update(status="bogus")

    def test_raw_update_with_bad_priority_is_refused(self):
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Ticket.objects.filter(pk=self.ticket.pk).update(priority="urgent!!")


class ChoiceListsInStepTest(TestCase):
    def test_constraint_values_match_the_choices(self):
        from apps.tickets.models import PRIORITY_VALUES, STATUS_VALUES

        self.assertEqual(STATUS_VALUES, [v for v, _ in Ticket.STATUS_CHOICES])
        self.assertEqual(PRIORITY_VALUES, [v for v, _ in Ticket.PRIORITY_CHOICES])
