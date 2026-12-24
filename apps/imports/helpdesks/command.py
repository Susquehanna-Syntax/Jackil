from django.core.management.base import BaseCommand, CommandError

from apps.imports.base import organization_named

from . import HelpdeskError
from .save import import_tickets


class HelpdeskCommand(BaseCommand):
    """What the commands for each help desk share."""

    client_class = None

    def add_arguments(self, parser):
        parser.add_argument("--url", required=True, help="Its address, with https://.")
        parser.add_argument("--organization", default="", help="Slug; the default one if left out.")
        parser.add_argument("--dry-run", action="store_true", help="Read everything, save nothing.")
        parser.add_argument(
            "--allow-http", action="store_true", help="Send the key over an open connection."
        )

    def handle(self, *args, **options):
        organization = organization_named(options["organization"])
        try:
            client = self.client_class(options["url"], allow_http=options["allow_http"])
            report = import_tickets(
                client, organization, dry_run=options["dry_run"], progress=self.stdout.write
            )
        except HelpdeskError as exc:
            raise CommandError(str(exc)) from exc
        report.write(self.stdout)
