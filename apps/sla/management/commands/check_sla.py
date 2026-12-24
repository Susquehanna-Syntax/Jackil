import logging

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.sla.models import SlaCheckStatus
from apps.sla.service import check_and_flag_breaches, escalate
from apps.tickets.models import Ticket

logger = logging.getLogger("jackil.sla")


class Command(BaseCommand):
    help = "Flag SLA breaches on open tickets and escalate."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        status = SlaCheckStatus.get_solo()
        try:
            checked, breached = self._check(options)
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
        checked = qs.count()
        self.stdout.write(f"Checked {checked} tickets, {breached} newly breached.")
        return checked, breached
