from decouple import config
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.imports.base import organization_named
from apps.imports.directories import DirectoryError, client_for
from apps.imports.directory_sync import SOURCES, sync


class Command(BaseCommand):
    help = (
        "Create and update accounts from Entra ID or LDAP. The scheduler runs it when "
        "DIRECTORY_SYNC_EVERY_MINUTES is set, with what the DIRECTORY_SYNC_ settings say."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--source",
            choices=SOURCES,
            help="Default: DIRECTORY_SYNC_SOURCE.",
        )
        parser.add_argument(
            "--organization", help="Slug. Default: DIRECTORY_SYNC_ORGANIZATION, or the first one."
        )
        parser.add_argument(
            "--deactivate-missing",
            action="store_true",
            help="Switch off accounts this sync created that the directory no longer lists.",
        )
        parser.add_argument(
            "--allow-many",
            action="store_true",
            help="Even when that is more than half of them.",
        )
        parser.add_argument("--dry-run", action="store_true", help="Say what would change.")

    def handle(self, *args, **options):
        source = options["source"] or config("DIRECTORY_SYNC_SOURCE", default="")
        slug = options["organization"] or config("DIRECTORY_SYNC_ORGANIZATION", default="")
        missing = options["deactivate_missing"] or config(
            "DIRECTORY_SYNC_DEACTIVATE_MISSING", default=False, cast=bool
        )
        if not source:
            raise CommandError("Say where from: --source entra or --source ldap.")
        organization = organization_named(slug)
        try:
            # Outside the transaction: a slow directory must not hold it open.
            people = client_for(source).list_users()
            with transaction.atomic():
                report = sync(
                    source,
                    people,
                    organization,
                    deactivate_missing=missing,
                    allow_many=options["allow_many"],
                )
                if options["dry_run"]:
                    transaction.set_rollback(True)
        except DirectoryError as exc:
            raise CommandError(str(exc)) from exc
        report.write(self.stdout)
