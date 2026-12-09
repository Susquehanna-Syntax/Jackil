import logging
import os
import signal
import time

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import close_old_connections

logger = logging.getLogger("jackil.scheduler")

POLL_INBOX_SECONDS_ENV = "JACKIL_POLL_INBOX_SECONDS"
CHECK_SLA_SECONDS_ENV = "JACKIL_CHECK_SLA_SECONDS"
WEBHOOK_SECONDS_ENV = "JACKIL_WEBHOOK_SECONDS"

DEFAULT_POLL_INBOX_SECONDS = 60
DEFAULT_CHECK_SLA_SECONDS = 300
DEFAULT_WEBHOOK_SECONDS = 15

# SIGTERM has to stop the container inside Docker's grace period, so the loop
# never sleeps in one piece for longer than this.
SLEEP_STEP_SECONDS = 5


def _env_seconds(name, default):
    raw = os.environ.get(name, "")
    return int(raw) if raw.strip().isdigit() else default


class Command(BaseCommand):
    help = "Run poll_inbox, check_sla and deliver_webhooks on an interval until stopped."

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
        next_inbox = 0.0
        next_sla = 0.0
        webhook_interval = options["webhook_seconds"]
        next_webhook = 0.0

        while not self.stopped:
            now = time.monotonic()
            if now >= next_inbox:
                self._run_job("poll_inbox")
                next_inbox = time.monotonic() + inbox_interval
            if now >= next_sla:
                self._run_job("check_sla")
                next_sla = time.monotonic() + sla_interval
            if now >= next_webhook:
                self._run_job("deliver_webhooks")
                next_webhook = time.monotonic() + webhook_interval
            if options["once"]:
                break
            self._sleep_until(min(next_inbox, next_sla, next_webhook))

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
