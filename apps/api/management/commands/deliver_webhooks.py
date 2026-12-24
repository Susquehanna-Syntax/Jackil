from django.core.management.base import BaseCommand

from apps.api.webhooks import deliver_due


class Command(BaseCommand):
    help = "Send queued webhook deliveries. Run from a scheduler or worker, not a request."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=20, help="Max deliveries per run.")

    def handle(self, *args, **options):
        delivered, failed = deliver_due(limit=options["limit"])
        self.stdout.write(f"Delivered {delivered}, failed {failed}.")
