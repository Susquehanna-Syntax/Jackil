from django.core.management.base import BaseCommand

from apps.inbox.poller import poll_inboxes


class Command(BaseCommand):
    help = "Fetch inbound email over IMAP and thread it onto tickets."

    def add_arguments(self, parser):
        parser.add_argument("--inbox", type=int, help="Only poll this inbox id.")
        parser.add_argument(
            "--force",
            action="store_true",
            help="Poll even if another poll holds the inbox's lock.",
        )

    def handle(self, *args, **options):
        poll_inboxes(self.stdout, inbox_id=options.get("inbox"), force=options.get("force", False))
