import threading
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.sla.models import SlaCheckStatus
from apps.tickets.models import Ticket


class RunSchedulerTests(TestCase):
    def test_once_runs_every_job(self):
        with patch("apps.sla.management.commands.run_scheduler.call_command") as mocked:
            call_command("run_scheduler", "--once")
        jobs = [c.args[0] for c in mocked.call_args_list]
        self.assertEqual(
            jobs,
            [
                "poll_inbox",
                "process_outbox",
                "check_sla",
                "run_automation_timers",
                "send_scheduled_reports",
                "crm_reminders",
                "crm_generate_invoices",
                "crm_client_reports",
                "crm_accounting_sync",
                "deliver_webhooks",
            ],
            f"jobs run: {jobs}",
        )

    def test_a_failing_job_does_not_stop_the_other(self):
        def side_effect(name, *args, **kwargs):
            if name == "poll_inbox":
                raise RuntimeError("imap down")

        with patch(
            "apps.sla.management.commands.run_scheduler.call_command", side_effect=side_effect
        ) as mocked:
            call_command("run_scheduler", "--once")
        jobs = [c.args[0] for c in mocked.call_args_list]
        self.assertEqual(
            jobs,
            [
                "poll_inbox",
                "process_outbox",
                "check_sla",
                "run_automation_timers",
                "send_scheduled_reports",
                "crm_reminders",
                "crm_generate_invoices",
                "crm_client_reports",
                "crm_accounting_sync",
                "deliver_webhooks",
            ],
            f"jobs run: {jobs}",
        )

    def test_a_hung_webhook_job_does_not_hold_up_mail_or_sla(self):
        """Webhooks run on their own thread, so a receiver that never answers
        leaves the mail and SLA loop running on schedule."""
        from apps.sla.management.commands.run_scheduler import Command

        cmd = Command()
        release = threading.Event()
        ran = []

        def job(name, *args, **kwargs):
            ran.append(name)
            if name == "deliver_webhooks":
                release.wait(5)
            elif ran.count("check_sla") >= 2:
                cmd.stopped = True
                release.set()

        with (
            patch("apps.sla.management.commands.run_scheduler.call_command", side_effect=job),
            patch("apps.sla.management.commands.run_scheduler.signal.signal"),
        ):
            cmd.handle(inbox_seconds=0, sla_seconds=0, webhook_seconds=0, once=False)
        release.set()
        self.assertEqual(ran.count("deliver_webhooks"), 1)
        self.assertGreaterEqual(ran.count("check_sla"), 2)

    def test_a_hung_mail_server_does_not_hold_up_polling_or_sla(self):
        """A batch of replies to a server that never answers takes minutes to
        time out; mail polling and SLA checks go on meanwhile."""
        from apps.sla.management.commands.run_scheduler import Command

        cmd = Command()
        release = threading.Event()
        ran = []

        def job(name, *args, **kwargs):
            ran.append(name)
            if name == "process_outbox":
                release.wait(5)
            elif ran.count("check_sla") >= 2:
                cmd.stopped = True
                release.set()

        with (
            patch("apps.sla.management.commands.run_scheduler.call_command", side_effect=job),
            patch("apps.sla.management.commands.run_scheduler.signal.signal"),
        ):
            cmd.handle(inbox_seconds=0, sla_seconds=0, webhook_seconds=0, once=False)
        release.set()
        self.assertEqual(ran.count("process_outbox"), 1)
        self.assertGreaterEqual(ran.count("poll_inbox"), 2)


class SlaCheckStatusTests(TestCase):
    def setUp(self):
        user = User.objects.create_user("agent", "agent@x.com", "pass")
        self.ticket = Ticket.objects.create(
            title="T", priority="high", status="open", created_by=user
        )

    def test_check_sla_records_its_last_run(self):
        call_command("check_sla")
        status = SlaCheckStatus.get_solo()
        self.assertIsNotNone(status.last_run_at, "last_run_at should be set")
        self.assertTrue(
            status.last_status.startswith("ok"), f"unexpected status: {status.last_status}"
        )

    def test_check_sla_records_an_error_and_raises(self):
        # A target already in the past forces a breach, so check_sla reaches
        # escalate() — and its error — without depending on SLA target timing.
        self.ticket.first_response_due = timezone.now() - timedelta(hours=1)
        self.ticket.save(update_fields=["first_response_due"])
        with patch("apps.sla.management.commands.check_sla.escalate", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                call_command("check_sla")
        status = SlaCheckStatus.get_solo()
        self.assertEqual(
            status.last_status, "error: boom", f"unexpected status: {status.last_status}"
        )


class SlaSettingsViewTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("adm", "adm@x.com", "pass", role="admin")
        self.client.force_login(self.admin)

    def test_sla_settings_shows_last_check(self):
        with patch("apps.sla.management.commands.check_sla.check_and_flag_breaches") as check:
            check.return_value = []
            call_command("check_sla")
        body = self.client.get(reverse("console:sla_settings")).content.decode()
        self.assertIn("Last SLA check", body, "page should show the last SLA check")

    def test_sla_settings_prompts_when_checks_never_ran(self):
        body = self.client.get(reverse("console:sla_settings")).content.decode()
        self.assertIn("have not run yet", body, "page should hint at the scheduler service")
