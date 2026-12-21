from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.inbox.email_service import process_due
from apps.inbox.models import OutboundEmail


class Command(BaseCommand):
    help = "Deliver due emails from the outbound queue, retrying failures."

    def add_arguments(self, parser):
        parser.add_argument(
            "--limit",
            type=int,
            default=50,
            help="Maximum number of messages to attempt.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report how many messages are due without sending anything.",
        )

    def handle(self, *args, **options):
        limit = options["limit"]
        if limit < 1:
            raise CommandError("--limit must be 1 or more.")
        if options["dry_run"]:
            due = OutboundEmail.objects.filter(
                status="queued", next_attempt_at__lte=timezone.now()
            ).count()
            self.stdout.write(f"{due} message(s) due")
            return

        # Failed deliveries are recorded on the row, never raised here, so the
        # scheduler keeps its exit code 0 and runs again on the next interval.
        counts = process_due(limit=limit)
        self.stdout.write(
            f"sent: {counts['sent']}, retried: {counts['retried']}, dead: {counts['dead']}"
        )
