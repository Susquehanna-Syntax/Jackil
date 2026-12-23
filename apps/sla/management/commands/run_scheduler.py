import logging
import os
import signal
import threading
import time

from django.apps import apps
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import close_old_connections, connection

logger = logging.getLogger("jackil.scheduler")

POLL_INBOX_SECONDS_ENV = "JACKIL_POLL_INBOX_SECONDS"
CHECK_SLA_SECONDS_ENV = "JACKIL_CHECK_SLA_SECONDS"
WEBHOOK_SECONDS_ENV = "JACKIL_WEBHOOK_SECONDS"
# Off until it is set.
DIRECTORY_MINUTES_ENV = "DIRECTORY_SYNC_EVERY_MINUTES"

DEFAULT_POLL_INBOX_SECONDS = 60
DEFAULT_CHECK_SLA_SECONDS = 300
DEFAULT_WEBHOOK_SECONDS = 15
# Jobs that only look at our own database.
TIMER_SECONDS = 60

# SIGTERM has to stop the container inside Docker's grace period, so the loop
# never sleeps in one piece for longer than this.
SLEEP_STEP_SECONDS = 5


def _env_seconds(name, default):
    raw = os.environ.get(name, "")
    return int(raw) if raw.strip().isdigit() else default


#: Jobs of apps an installation can leave out.
CRM = apps.is_installed("apps.crm")
OPTIONAL_JOBS = ["crm_reminders", "crm_generate_invoices", "crm_client_reports"] if CRM else []
#: These wait for somebody else's server.
OPTIONAL_SENDERS = ["crm_accounting_sync"] if CRM else []


def _senders():
    """The jobs that wait for other servers, with their seconds in between."""
    jobs = dict.fromkeys(OPTIONAL_SENDERS, TIMER_SECONDS)
    if minutes := _env_seconds(DIRECTORY_MINUTES_ENV, 0):
        jobs["sync_directory"] = minutes * 60
    return jobs


class Command(BaseCommand):
    help = (
        "Run poll_inbox, process_outbox, check_sla, run_automation_timers, "
        "send_scheduled_reports, crm_reminders, crm_generate_invoices, crm_client_reports, "
        "crm_accounting_sync, sync_directory and deliver_webhooks on an interval until stopped."
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.stopped = False

    def add_arguments(self, parser):
        parser.add_argument(
            "--inbox-seconds",
            type=int,
            default=_env_seconds(POLL_INBOX_SECONDS_ENV, DEFAULT_POLL_INBOX_SECONDS),
            help="Seconds between inbox polls.",
        )
        parser.add_argument(
            "--sla-seconds",
            type=int,
            default=_env_seconds(CHECK_SLA_SECONDS_ENV, DEFAULT_CHECK_SLA_SECONDS),
            help="Seconds between SLA checks.",
        )
        parser.add_argument(
            "--webhook-seconds",
            type=int,
            default=_env_seconds(WEBHOOK_SECONDS_ENV, DEFAULT_WEBHOOK_SECONDS),
            help="Seconds between sends of queued webhooks.",
        )
        parser.add_argument(
            "--once",
            action="store_true",
            help="Run each job once and exit.",
        )

    def handle(self, *args, **options):
        signal.signal(signal.SIGTERM, self._stop)
        signal.signal(signal.SIGINT, self._stop)

        inbox_interval = options["inbox_seconds"]
        sla_interval = options["sla_seconds"]
        webhook_interval = options["webhook_seconds"]

        if options["once"]:
            for name in (
                "poll_inbox",
                "process_outbox",
                "check_sla",
                "run_automation_timers",
                "send_scheduled_reports",
                *OPTIONAL_JOBS,
                *_senders(),
                "deliver_webhooks",
            ):
                self._run_job(name)
            return

        # Webhook receivers and mail servers are outside Jackil's control: a
        # slow one must not hold up mail polling or SLA checks, so each sender
        # gets its own thread. Outbound email rides the inbox cadence.
        senders = [
            threading.Thread(target=self._loop, args=(intervals,), name=name, daemon=True)
            for name, intervals in (
                ("jackil-webhooks", {"deliver_webhooks": webhook_interval}),
                ("jackil-outbox", {"process_outbox": inbox_interval}),
                *((f"jackil-{name}", {name: every}) for name, every in _senders().items()),
            )
        ]
        for sender in senders:
            sender.start()
        self._loop(
            {
                "poll_inbox": inbox_interval,
                "check_sla": sla_interval,
                "run_automation_timers": TIMER_SECONDS,
                "send_scheduled_reports": TIMER_SECONDS,
                **dict.fromkeys(OPTIONAL_JOBS, TIMER_SECONDS),
            }
        )
        for sender in senders:
            sender.join(timeout=SLEEP_STEP_SECONDS * 2)

    def _loop(self, intervals):
        """Run each job when it falls due, until the scheduler is stopped."""
        due = dict.fromkeys(intervals, 0.0)
        try:
            while not self.stopped:
                for name, interval in intervals.items():
                    if time.monotonic() >= due[name]:
                        self._run_job(name)
                        due[name] = time.monotonic() + interval
                self._sleep_until(min(due.values()))
        finally:
            connection.close()

    def _stop(self, signum, frame):
        self.stopped = True

    def _run_job(self, name):
        close_old_connections()
        try:
            call_command(name)
        except Exception:
            logger.exception("%s failed; scheduler keeps running", name)

    def _sleep_until(self, deadline):
        while not self.stopped:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(remaining, SLEEP_STEP_SECONDS))
