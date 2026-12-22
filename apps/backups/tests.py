"""Tests for `manage.py backup` (issue #22, phase 22.1)."""

import io
import json
import os
import tarfile
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.backups import archive


class ArchiveNameTests(TestCase):
    def test_archive_name_matches_pattern(self):
        name = archive.archive_name(timezone.now())
        self.assertTrue(archive.NAME_RE.match(name), name)
        self.assertRegex(name, r"^jackil-\d{8}T\d{6}Z\.tar\.gz$")
        self.assertTrue(name.endswith("Z.tar.gz"))  # the stamp is UTC


class TempDirMixin:
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.backup_dir = Path(self._tmp.name)


class WriteArchiveTests(TempDirMixin, TestCase):
    def test_write_archive_contains_manifest_and_db(self):
        with self.settings(BACKUP_DIR=str(self.backup_dir)):
            path = archive.write_archive()
        self.assertTrue(archive.NAME_RE.match(path.name), path.name)
        self.assertEqual(path.parent, self.backup_dir)
        with tarfile.open(path, "r:gz") as tar:
            names = tar.getnames()
            self.assertIn("manifest.json", names)
            kind = archive.current_database_engine()
            self.assertIn({"sqlite": "database.sqlite3"}.get(kind, "database.dump"), names)
            manifest = json.loads(tar.extractfile("manifest.json").read())
        self.assertEqual(manifest["format"], archive.FORMAT_VERSION)
        self.assertEqual(manifest["database"], kind)
        self.assertIn("created_at", manifest)
        self.assertIn("app_version", manifest)
        self.assertIn("tickets", manifest["migrations"])  # latest applied per app

    def test_archive_and_folder_are_owner_only(self):
        target = self.backup_dir / "nested"
        with self.settings(BACKUP_DIR=str(target)):
            path = archive.write_archive()
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)

    def test_backup_dir_inside_media_or_static_is_refused(self):
        media = self.backup_dir / "media"
        media.mkdir()
        for name in ("MEDIA_ROOT", "STATIC_ROOT"):
            with (
                self.subTest(name),
                self.settings(BACKUP_DIR=str(media / "backups"), **{name: str(media)}),
            ):
                with self.assertRaises(RuntimeError):
                    archive.write_archive()
        self.assertFalse((media / "backups").exists())

    def test_links_and_restore_leftovers_are_left_out(self):
        media = self.backup_dir / "media"
        (media / "tickets").mkdir(parents=True)
        (media / "tickets" / "a.txt").write_text("kept")
        (media / ".restore-old-x").mkdir()
        (media / ".restore-old-x" / "b.txt").write_text("leftover")
        secret = self.backup_dir / "outside.txt"
        secret.write_text("not for the archive")
        (media / "planted").symlink_to(secret)
        (media / "tickets" / "folder").symlink_to(self.backup_dir)
        with self.settings(BACKUP_DIR=str(self.backup_dir / "out"), MEDIA_ROOT=str(media)):
            path = archive.write_archive()
        with tarfile.open(path, "r:gz") as tar:
            names = [n for n in tar.getnames() if n.startswith("media")]
        self.assertEqual(names, ["media", "media/tickets", "media/tickets/a.txt"])

    def test_partial_file_not_left_on_failure(self):
        with self.settings(BACKUP_DIR=str(self.backup_dir)):
            with patch.object(archive, "_build_tar", side_effect=RuntimeError("tar exploded")):
                with self.assertRaises(RuntimeError):
                    archive.write_archive()
        # Neither a `.partial` nor a scratch directory survives the failure.
        self.assertEqual(list(self.backup_dir.iterdir()), [])


class PruneTests(TempDirMixin, TestCase):
    def _make(self, name: str, age_days: float) -> Path:
        path = self.backup_dir / name
        path.write_bytes(b"x")
        stamp = (timezone.now() - timedelta(days=age_days)).timestamp()
        os.utime(path, (stamp, stamp))
        return path

    def test_prune_by_age_keeps_newest(self):
        gone1 = self._make("jackil-20260101T000000Z.tar.gz", 40)
        gone2 = self._make("jackil-20260201T000000Z.tar.gz", 30)
        kept_fresh = self._make("jackil-20260301T000000Z.tar.gz", 2)
        # Older than the cut-off, but the newest archive this module made.
        kept_newest = self._make("jackil-20260401T000000Z.tar.gz", 20)
        untouched = self._make("notes.txt", 90)  # not an archive name: ignore
        with self.settings(BACKUP_DIR=str(self.backup_dir)):
            removed = archive.prune(14)
        self.assertEqual(removed, sorted([gone1.name, gone2.name]))
        self.assertTrue(kept_fresh.exists())
        self.assertTrue(kept_newest.exists())
        self.assertTrue(untouched.exists())


class BackupCommandTests(TestCase):
    def test_backup_command_prints_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = io.StringIO()
            with self.settings(BACKUP_DIR=tmp):
                call_command("backup", stdout=out)
            printed = Path(out.getvalue().strip())
            self.assertTrue(archive.NAME_RE.match(printed.name), printed)
            self.assertTrue(printed.is_file())


class S3Tests(TestCase):
    def test_s3_upload_skipped_when_bucket_unset(self):
        with self.settings(BACKUP_S3_BUCKET=""):
            with patch.object(archive, "_s3_client") as make_client:
                archive.upload_s3(Path("jackil-20261213T000000Z.tar.gz"))
        make_client.assert_not_called()


class UpgradeVerifyTests(TestCase):
    """scripts/upgrade_verify.py, which CI runs around a real upgrade."""

    def test_notices_what_an_upgrade_lost(self):
        from apps.accounts.models import User
        from apps.tickets.models import Ticket, TicketMessage
        from scripts.upgrade_verify import broken_pages, differences, snapshot

        User.objects.create_user("root", password="pw", role="admin")
        ticket = Ticket.objects.create(title="Printer", description="d")
        TicketMessage.objects.create(ticket=ticket, body="Hello")
        before = json.loads(json.dumps(snapshot()))
        self.assertEqual(differences(before, snapshot()), [])
        self.assertEqual(broken_pages(), [])
        Ticket.objects.filter(pk=ticket.pk).update(title="Other")
        TicketMessage.objects.all().delete()
        self.assertEqual(
            [line.partition(":")[0] for line in differences(before, snapshot())],
            ["tickets", "messages"],
        )
