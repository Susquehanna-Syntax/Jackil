from django.core.management.base import BaseCommand

from apps.imports.base import organization_named
from apps.imports.services import import_items


class Command(BaseCommand):
    help = "Import Dynamic Items from a CSV file."

    def add_arguments(self, parser):
        parser.add_argument("--csv", required=True, help="Path to the items CSV.")
        parser.add_argument("--kind", required=True, help="Slug of the ItemKind to import.")
        parser.add_argument("--organization", default="", help="Slug; the default one if left out.")
        parser.add_argument("--dry-run", action="store_true", help="Roll back all changes.")

    def handle(self, *args, **options):
        report = import_items(
            options["csv"],
            organization_named(options["organization"]),
            options["kind"],
            dry_run=options["dry_run"],
        )
        report.write(self.stdout)
