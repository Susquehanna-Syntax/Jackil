"""Restore the database and media from a backup archive (issue #22, phase 22.2).

The counterpart to `manage.py backup`: it refuses to run without ``--yes`` so a
typo can never overwrite a live install, checks the archive's engine against
this instance before touching anything, and runs ``migrate`` last so an older
snapshot is brought forward to the schema the code expects.
"""

import logging
import shutil
import tempfile
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from ... import archive

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        "Replace the database and media with a backup archive, then run "
        "migrations. Stop the web and scheduler services first. The archive "
        "does not hold the encryption key: keep the same SECRET_KEY and "
        "JACKIL_ENCRYPTION_KEY (or the key file in JACKIL_DATA_DIR), or stored "
        "mailbox passwords cannot be read. Refuses to run without --yes."
    )

    def add_arguments(self, parser):
        parser.add_argument("archive", help="path to a jackil-*.tar.gz backup archive")
        parser.add_argument(
            "--yes",
            action="store_true",
            help="carry out the restore; without it only the plan is printed and it exits 1",
        )

    def handle(self, *args, **options):
        archive_path = Path(options["archive"])
        if not archive_path.is_file():
            raise CommandError(f"no such archive: {archive_path}")
        engine = archive.current_database_engine()

        self.stdout.write(f"Restore plan for {archive_path}:")
        self.stdout.write(f"  - replace this instance's {engine} database from the archive")
        self.stdout.write(f"  - replace the files in {settings.MEDIA_ROOT}")
        self.stdout.write("  - run migrate to bring the restored schema up to this code")
        self.stdout.write(
            "Stop the web and scheduler services first. Keep the same encryption key "
            "and SECRET_KEY, or stored mailbox passwords cannot be read."
        )
        if not options["yes"]:
            raise CommandError("refusing to restore: re-run with --yes to confirm")

        work = staged = old = None
        try:
            # The extracted dump holds password hashes, so the folder is
            # owner-only, like `backup` makes it.
            out = archive.backup_dir()
            out.mkdir(mode=0o700, parents=True, exist_ok=True)
            out.chmod(0o700)
            work = Path(tempfile.mkdtemp(prefix=".restore-", dir=str(out)))
            manifest = archive.extract_archive(archive_path, work)
            archived_engine = manifest.get("database")
            if archived_engine != engine:
                raise CommandError(
                    f"archive was taken from a '{archived_engine}' database but this "
                    f"instance uses '{engine}'; restore it on a matching engine"
                )
            archive.check_dump(work, engine)
            # Everything slow or likely to fail comes before the first change:
            # then the database in one transaction, then the files by rename.
            staged = archive.stage_media(work)
            archive.restore_database(work)
            old = archive.swap_media(staged)
            call_command("migrate", interactive=False)
        except Exception as exc:
            if old is not None:
                raise CommandError(
                    f"the backup is in place but migrating it failed: {exc}. "
                    f"The previous files are in {old}."
                ) from exc
            if isinstance(exc, CommandError):
                raise
            raise CommandError(f"restore failed: {exc}") from exc
        finally:
            if work is not None:
                shutil.rmtree(work, ignore_errors=True)
            if staged is not None and old is None:
                shutil.rmtree(staged, ignore_errors=True)

        shutil.rmtree(old, ignore_errors=True)
        self.stdout.write("restore complete")
