"""Write a backup archive to BACKUP_DIR (issue #22, phase 22.1)."""

import logging

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from ... import archive

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = (
        "Write a timestamped backup archive (database + media + manifest), "
        "prune archives older than BACKUP_RETENTION_DAYS, and copy it to S3 "
        "when BACKUP_S3_BUCKET is set."
    )

    def handle(self, *args, **options):
        try:
            path = archive.write_archive()
        except Exception as exc:
            raise CommandError(f"backup failed: {exc}") from exc
        self.stdout.write(str(path))
        for name in archive.prune(settings.BACKUP_RETENTION_DAYS):
            logger.info("pruned old backup %s", name)
        if settings.BACKUP_S3_BUCKET:
            try:
                archive.upload_s3(path)
            except Exception as exc:
                logger.exception("S3 upload of %s failed; local archive kept", path.name)
                raise CommandError(f"S3 upload failed: {exc}") from exc
