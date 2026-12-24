"""Tests for `manage.py restore_backup` (issue #22, phase 22.2).

The restore must refuse to run by accident, refuse an archive from a
different engine, put the database and media back the way they were, and
migrate the schema forward afterwards. Extraction is the security surface:
a crafted archive that points outside its destination is refused outright.
"""

import io
import json
import tarfile
import tempfile
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase

from apps.accounts.models import User
from apps.backups import archive
from apps.tickets.models import Ticket


class RestoreMixin:
    """A scratch BACKUP_DIR and a scratch MEDIA_ROOT, neither inside the other."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.backup_dir = root / "backups"
        self.backup_dir.mkdir()
        self.media_root = root / "media"
        self.media_root.mkdir()
        self.user = User.objects.create_user("aria", "aria@x.com", "pw", role="agent")

    def settings_overrides(self):
        return self.settings(BACKUP_DIR=str(self.backup_dir), MEDIA_ROOT=str(self.media_root))

    def _snapshot(self):
        return archive.write_archive()

    def _rewrite_manifest(self, archive_path: Path, **changes) -> Path:
        """Copy an archive, editing manifest.json, to prove the checks read it."""
        target = self.backup_dir / f"edited-{archive_path.name}"
        with tarfile.open(archive_path, "r:gz") as src, tarfile.open(target, "w:gz") as dst:
            for member in src.getmembers():
                if member.name == "manifest.json":
                    manifest = json.loads(src.extractfile(member).read())
                    manifest.update(changes)
                    payload = json.dumps(manifest).encode()
                    member.size = len(payload)
                    dst.addfile(member, io.BytesIO(payload))
                else:
                    handle = src.extractfile(member)
                    dst.addfile(member, handle if handle else None)
        return target


class RestoreCommandTests(RestoreMixin, TransactionTestCase):
    def test_restore_refuses_without_yes(self):
        with self.settings_overrides():
            snap = self._snapshot()
            Ticket.objects.create(title="later", description="", created_by=self.user)
            out = io.StringIO()
            with self.assertRaises(CommandError):
                call_command("restore_backup", str(snap), stdout=out)
            # The plan is printed, but the refusal changed nothing: the ticket
            # added after the snapshot is still there and the archive survives.
            self.assertIn("Restore plan", out.getvalue())
            self.assertEqual(Ticket.objects.filter(title="later").count(), 1)
            self.assertTrue(snap.is_file())

    def test_restore_refuses_unknown_format(self):
        with self.settings_overrides():
            snap = self._snapshot()
            bad = self._rewrite_manifest(snap, format=archive.FORMAT_VERSION + 1)
            before = Ticket.objects.count()
            with self.assertRaises(CommandError) as ctx:
                call_command("restore_backup", str(bad), "--yes")
            self.assertIn("format", str(ctx.exception))
            self.assertEqual(Ticket.objects.count(), before)

    def test_restore_refuses_archive_without_manifest(self):
        headless = self.backup_dir / "headless.tar.gz"
        with tarfile.open(headless, "w:gz") as tar:
            payload = b"not-a-db"
            member = tarfile.TarInfo("database.sqlite3")
            member.size = len(payload)
            tar.addfile(member, io.BytesIO(payload))
        before = Ticket.objects.count()
        with self.settings_overrides():
            with self.assertRaises(CommandError) as ctx:
                call_command("restore_backup", str(headless), "--yes")
        self.assertIn("restore failed", str(ctx.exception))
        self.assertEqual(Ticket.objects.count(), before)

    def test_restore_refuses_engine_mismatch(self):
        with self.settings_overrides():
            snap = self._snapshot()
            engine = archive.current_database_engine()
            other = "postgresql" if engine == "sqlite" else "sqlite"
            bad = self._rewrite_manifest(snap, database=other)
            before = Ticket.objects.count()
            with self.assertRaises(CommandError) as ctx:
                call_command("restore_backup", str(bad), "--yes")
            message = str(ctx.exception)
            self.assertIn(other, message)  # names both the archive and this instance
            self.assertIn(engine, message)
            self.assertEqual(Ticket.objects.count(), before)

    def test_restore_refuses_crafted_archive_and_writes_nothing_outside(self):
        evil = self.backup_dir / "evil.tar.gz"
        with tarfile.open(evil, "w:gz") as tar:
            manifest = json.dumps({"format": 1, "database": "sqlite"}).encode()
            member = tarfile.TarInfo("manifest.json")
            member.size = len(manifest)
            tar.addfile(member, io.BytesIO(manifest))
            payload = b"pwned"
            escape = tarfile.TarInfo("../escape")
            escape.size = len(payload)
            tar.addfile(escape, io.BytesIO(payload))
            link = tarfile.TarInfo("abslink")
            link.type = tarfile.SYMTYPE
            link.linkpath = "/etc/passwd"
            tar.addfile(link)

        before = Ticket.objects.count()
        with self.settings_overrides():
            with self.assertRaises(CommandError) as ctx:
                call_command("restore_backup", str(evil), "--yes")
        self.assertIn("restore failed", str(ctx.exception))

        # The `..` member and the absolute symlink never left the temp dir.
        self.assertFalse((self.backup_dir / "escape").exists())
        self.assertFalse((self.backup_dir / "abslink").exists())
        # The scratch temp dir is cleaned up; only the evil archive survives.
        self.assertEqual([p.name for p in self.backup_dir.iterdir()], ["evil.tar.gz"])
        self.assertEqual(Ticket.objects.count(), before)


class RestoreEffectTests(RestoreMixin, TransactionTestCase):
    def test_restore_round_trip(self):
        with self.settings_overrides():
            kept = Ticket.objects.create(title="kept", description="", created_by=self.user)
            snap = self._snapshot()
            snapshot_count = Ticket.objects.count()
            Ticket.objects.create(title="added", description="", created_by=self.user)
            self.assertEqual(Ticket.objects.filter(title="added").count(), 1)
            call_command("restore_backup", str(snap), "--yes")
            # The count is back to the snapshot: the later ticket is gone and
            # the one taken inside the snapshot is still there.
            self.assertEqual(Ticket.objects.filter(title="added").count(), 0)
            self.assertEqual(Ticket.objects.count(), snapshot_count)
            self.assertTrue(Ticket.objects.filter(pk=kept.pk).exists())

    def test_restore_creates_missing_backup_dir(self):
        # A fresh install has no BACKUP_DIR yet; the restore still needs one
        # for its temp dir, and it must be owner-only like `backup` makes it.
        with self.settings_overrides():
            snap = self._snapshot()
            Ticket.objects.create(title="gone", description="", created_by=self.user)
            fresh = self.backup_dir / "fresh"
            with self.settings(BACKUP_DIR=str(fresh)):
                call_command("restore_backup", str(snap), "--yes")
            self.assertTrue(fresh.is_dir())
            self.assertEqual(fresh.stat().st_mode & 0o777, 0o700)
            self.assertEqual(list(fresh.iterdir()), [])
            self.assertEqual(Ticket.objects.filter(title="gone").count(), 0)

    def test_restore_restores_media(self):
        note = self.media_root / "notes.txt"
        with self.settings_overrides():
            note.write_bytes(b"before")
            snap = self._snapshot()
            note.write_bytes(b"after")
            call_command("restore_backup", str(snap), "--yes")
            self.assertEqual(note.read_bytes(), b"before")
            # The previous files are removed after a successful restore.
            self.assertEqual([p.name for p in self.media_root.iterdir()], ["notes.txt"])

    def test_restore_runs_migrate(self):
        with self.settings_overrides():
            snap = self._snapshot()
            real = call_command
            with patch(
                "apps.backups.management.commands.restore_backup.call_command", wraps=real
            ) as spy:
                call_command("restore_backup", str(snap), "--yes")
            spy.assert_any_call("migrate", interactive=False)

    def test_failed_migrate_keeps_the_previous_files(self):
        note = self.media_root / "notes.txt"
        with self.settings_overrides():
            note.write_bytes(b"before")
            snap = self._snapshot()
            note.write_bytes(b"after")
            with (
                patch(
                    "apps.backups.management.commands.restore_backup.call_command",
                    side_effect=RuntimeError("migrate exploded"),
                ),
                self.assertRaisesRegex(CommandError, "previous files are in"),
            ):
                call_command("restore_backup", str(snap), "--yes")
            (old,) = self.media_root.glob(".restore-old-*")
            self.assertEqual((old / "notes.txt").read_bytes(), b"after")
            self.assertEqual(note.read_bytes(), b"before")

    def test_media_root_itself_is_never_renamed(self):
        # In Docker it is a mounted volume in a folder the app cannot write to.
        with self.settings_overrides():
            (self.media_root / "a.txt").write_bytes(b"a")
            snap = self._snapshot()
            (self.media_root / "b.txt").write_bytes(b"b")
            inode = self.media_root.stat().st_ino
            parent = self.media_root.parent
            parent.chmod(0o500)
            self.addCleanup(parent.chmod, 0o700)
            call_command("restore_backup", str(snap), "--yes")
            self.assertEqual(self.media_root.stat().st_ino, inode)
            self.assertEqual([p.name for p in self.media_root.iterdir()], ["a.txt"])

    def test_failed_database_restore_changes_nothing(self):
        note = self.media_root / "notes.txt"
        with self.settings_overrides():
            note.write_bytes(b"before")
            snap = self._snapshot()
            note.write_bytes(b"after")
            Ticket.objects.create(title="later", description="", created_by=self.user)
            with (
                patch.object(archive, "restore_database", side_effect=RuntimeError("no")),
                self.assertRaises(CommandError),
            ):
                call_command("restore_backup", str(snap), "--yes")
            self.assertEqual([p.name for p in self.media_root.iterdir()], ["notes.txt"])
            self.assertEqual(note.read_bytes(), b"after")
            self.assertTrue(Ticket.objects.filter(title="later").exists())

    def test_tables_newer_than_the_backup_are_removed(self):
        # A backup from an older release, restored on a newer one: migrate has
        # to create the new tables itself.
        with self.settings_overrides():
            snap = self._snapshot()
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE added_by_a_newer_release (id integer)")
            call_command("restore_backup", str(snap), "--yes")
            self.assertNotIn("added_by_a_newer_release", connection.introspection.table_names())


@skipUnless(connection.vendor == "postgresql", "PostgreSQL only")
class PostgresRestoreTests(RestoreMixin, TransactionTestCase):
    def test_an_error_in_the_dump_rolls_everything_back(self):
        Ticket.objects.create(title="still here", description="", created_by=self.user)
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            archive.dump_database(work)
            real = archive._without_newer_settings

            def broken(script):
                out = real(script)
                with out.open("a") as handle:
                    handle.write("\nSELECT no_such_function();\n")
                return out

            with (
                patch.object(archive, "_without_newer_settings", broken),
                self.assertRaisesRegex(RuntimeError, "no_such_function"),
            ):
                archive.restore_database(work)
        self.assertTrue(Ticket.objects.filter(title="still here").exists())

    def test_a_shell_command_in_the_dump_is_not_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            archive.dump_database(work)
            real = archive._without_newer_settings

            def tampered(script):
                out = real(script)
                text = out.read_text()
                self.assertIn("\n\\unrestrict ", text)
                out.write_text(
                    text.replace("\n\\unrestrict ", f"\n\\! touch {work}/ran\n\\unrestrict ")
                )
                return out

            with (
                patch.object(archive, "_without_newer_settings", tampered),
                self.assertRaisesRegex(RuntimeError, "restricted"),
            ):
                archive.restore_database(work)
            self.assertFalse((work / "ran").exists())

    def test_the_postgres_tools_do_not_get_our_secrets(self):
        with (
            patch.dict("os.environ", {"SECRET_KEY": "s", "AWS_SECRET_ACCESS_KEY": "a"}),
            patch.object(archive.subprocess, "run") as run,
        ):
            run.return_value.returncode = 0
            archive.dump_database(Path("/nowhere"))
        env = run.call_args.kwargs["env"]
        self.assertIn("PGPASSWORD", env)
        self.assertNotIn("SECRET_KEY", env)
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", env)


class PreambleTests(SimpleTestCase):
    def test_a_script_that_allows_shell_commands_is_refused(self):
        good = "--\n-- PostgreSQL database dump\n--\n\n\\restrict ourkey\n\nSET x = 0;\n"
        refused = {
            "no marker": "--\nSET x = 0;\n-- \\restrict ourkey\n",
            "forged with another key": good.replace("ourkey", "forged"),
            "command before the marker": "--\n\\! touch /tmp/ran\n\\restrict ourkey\n",
            "command before a forged marker": "\\! id\n\\restrict forged\n",
            "empty": "",
        }
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "dump.sql"
            script.write_text(good)
            archive._require_restricted(script, "ourkey")
            for name, text in refused.items():
                script.write_text(text)
                with self.subTest(name), self.assertRaisesRegex(RuntimeError, "restrict"):
                    archive._require_restricted(script, "ourkey")

    def test_only_the_preamble_loses_the_newer_setting(self):
        line = "SET transaction_timeout = 0;\n"
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "dump.sql"
            script.write_text(f"SET lock_timeout = 0;\n{line}CREATE TABLE t ();\n{line}")
            out = archive._without_newer_settings(script).read_text()
            self.assertEqual(out, f"SET lock_timeout = 0;\nCREATE TABLE t ();\n{line}")
            script.write_text(f"CREATE TABLE t ();\n{line}")
            self.assertEqual(
                archive._without_newer_settings(script).read_text(), script.read_text()
            )
