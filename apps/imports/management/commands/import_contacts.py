from django.core.management.base import BaseCommand

from apps.imports.base import organization_named
from apps.imports.services import import_contacts


class Command(BaseCommand):
    help = "Import customer contacts from a CSV file."

    def add_arguments(self, parser):
        parser.add_argument("--csv", required=True, help="Path to the contacts CSV.")
        parser.add_argument("--department", default="", help="Department for imported users.")
        parser.add_argument("--organization", default="", help="Slug; the default one if left out.")
        parser.add_argument("--dry-run", action="store_true", help="Roll back all changes.")

    def handle(self, *args, **options):
        report = import_contacts(
            options["csv"],
            organization_named(options["organization"]),
            department=options["department"],
            dry_run=options["dry_run"],
        )
        report.write(self.stdout)
