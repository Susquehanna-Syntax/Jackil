import logging
from contextlib import nullcontext

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.sla.models import SlaCheckStatus
from apps.sla.service import check_and_flag_breaches, check_warnings, escalate, warn
from apps.tickets.models import Ticket

logger = logging.getLogger("jackil.sla")


class Command(BaseCommand):
    help = "Flag SLA breaches on open tickets and escalate; warn of those that are near."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        status = SlaCheckStatus.get_solo()
        try:
            with transaction.atomic() if options["dry_run"] else nullcontext():
                checked, breached = self._check(options)
                if options["dry_run"]:
                    # What was flagged only to be counted still has to be escalated.
                    transaction.set_rollback(True)
        except Exception as exc:
            status.last_run_at = timezone.now()
            status.last_status = f"error: {exc}"[:255]
            status.save(update_fields=["last_run_at", "last_status"])
            raise
        status.last_run_at = timezone.now()
        status.last_status = f"ok: checked {checked}, {breached} newly breached"[:255]
        status.save(update_fields=["last_run_at", "last_status"])

    def _check(self, options):
        # Pending tickets have a paused SLA clock and must not breach.
        qs = Ticket.objects.filter(status__in=["open", "in_progress"])
        breached = 0
        for ticket in qs:
            newly = check_and_flag_breaches(ticket)
            if newly:
                breached += 1
                if not options["dry_run"]:
                    escalate(ticket, newly)
                self.stdout.write(
                    f"{ticket.display_key} {ticket.title[:40]} — breached: {', '.join(newly)}"
                )
            near = check_warnings(ticket) if options["dry_run"] else warn(ticket)
            if near:
                self.stdout.write(
                    f"{ticket.display_key} {ticket.title[:40]} — near: {', '.join(near)}"
                )
        checked = qs.count()
        self.stdout.write(f"Checked {checked} tickets, {breached} newly breached.")
        return checked, breached
