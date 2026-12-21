"""Mailbox passwords encrypted at rest (issue #12)."""

import base64
import hashlib
import shutil
import stat
import tempfile
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet
from django.conf import settings
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase, override_settings

from apps.accounts.models import User
from apps.inbox.admin import InboxAdmin
from apps.inbox.models import Inbox
from config import crypto
from config.secrets import write_key_file


class CryptoIsolationMixin:
    """Each test gets a private DATA_DIR so key-file behaviour is isolated."""

    def setUp(self):
        super().setUp()
        self.data_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.data_dir, True)
        override = override_settings(DATA_DIR=self.data_dir)
        override.enable()
        self.addCleanup(override.disable)
        # A temporary directory is not a volume; say it is durable.
        durable = patch("config.secrets.durable", lambda directory: True)
        durable.start()
        self.addCleanup(durable.stop)
        crypto.clear_key_cache()
        self.addCleanup(crypto.clear_key_cache)

    def raw_password(self, pk, field):
        sql = f"SELECT {field} FROM {Inbox._meta.db_table} WHERE id = %s"
        with connection.cursor() as cur:
            cur.execute(sql, [pk])
            return cur.fetchone()[0]


class EncryptedInboxPasswordTests(CryptoIsolationMixin, TestCase):
    def _make(self, **kwargs):
        defaults = {"name": "Support", "email_address": "s@x.com"}
        defaults.update(kwargs)
        return Inbox.objects.create(**defaults)

    def test_password_is_stored_encrypted(self):
        inbox = self._make(smtp_password="hunter2", imap_password="inbox3")
        # values_list() runs the field's from_db_value in this Django, so
        # read the raw column over SQL.
        raw_smtp = self.raw_password(inbox.pk, "smtp_password")
        raw_imap = self.raw_password(inbox.pk, "imap_password")
        self.assertTrue(raw_smtp.startswith(crypto.PREFIX))
        self.assertNotIn("hunter2", raw_smtp)
        self.assertTrue(raw_imap.startswith(crypto.PREFIX))
        self.assertNotIn("inbox3", raw_imap)

    def test_round_trip_returns_plaintext(self):
        inbox = self._make(smtp_password="hunter2", imap_password="inbox3")
        inbox.refresh_from_db()
        self.assertEqual(inbox.smtp_password, "hunter2")
        self.assertEqual(inbox.imap_password, "inbox3")

    def test_saving_twice_does_not_double_encrypt(self):
        inbox = self._make(smtp_password="hunter2")
        inbox.save()
        inbox.save()
        raw = self.raw_password(inbox.pk, "smtp_password")
        self.assertEqual(raw.count(crypto.PREFIX), 1)
        inbox.refresh_from_db()
        self.assertEqual(inbox.smtp_password, "hunter2")

    def test_legacy_plaintext_is_readable(self):
        inbox = self._make()
        # Written before this phase, rows held plain text. A queryset .update()
        # now runs get_prep_value (and so encrypts), so write raw SQL instead.
        sql = f"UPDATE {Inbox._meta.db_table} SET imap_password = 'legacy' WHERE id = %s"
        with connection.cursor() as cur:
            cur.execute(sql, [inbox.pk])
        inbox.refresh_from_db()
        self.assertEqual(inbox.imap_password, "legacy")

    def test_blank_password_stays_blank(self):
        inbox = self._make(smtp_password="", imap_password="")
        self.assertEqual(self.raw_password(inbox.pk, "smtp_password"), "")
        inbox.refresh_from_db()
        self.assertEqual(inbox.smtp_password, "")
        self.assertEqual(inbox.imap_password, "")

    def test_undecryptable_value_raises_value_error(self):
        inbox = self._make()
        Inbox.objects.filter(pk=inbox.pk).update(smtp_password="enc1:garbage")
        with self.assertRaises(ValueError) as cm:
            Inbox.objects.get(pk=inbox.pk)
        self.assertNotIn("garbage", str(cm.exception))

    def test_key_file_is_written_with_mode_600_and_reused(self):
        inbox = self._make(smtp_password="hunter2")
        key_path = self.data_dir / "encryption_key"
        self.assertTrue(key_path.exists())
        self.assertEqual(stat.S_IMODE(key_path.stat().st_mode), 0o600)
        first_bytes = key_path.read_bytes()
        crypto.clear_key_cache()
        inbox.refresh_from_db()
        self.assertEqual(inbox.smtp_password, "hunter2")
        self.assertEqual(key_path.read_bytes(), first_bytes)

    def test_secret_key_fallback_decrypts_legacy_ciphertext(self):
        # Ciphertext written when SECRET_KEY was the only key source.
        derived = base64.urlsafe_b64encode(
            hashlib.sha256(b"jackil-secrets:" + settings.SECRET_KEY.encode()).digest()
        )
        legacy_token = Fernet(derived).encrypt(b"oldsecret").decode()
        self.assertEqual(crypto.decrypt_text(crypto.PREFIX + legacy_token), "oldsecret")
        # The active key is the generated file key, not the derived one, so
        # the SECRET_KEY fallback is what decrypted above.
        crypto.encrypt_text("fresh")
        self.assertNotEqual(derived, (self.data_dir / "encryption_key").read_bytes())


class InboxAdminWriteOnlyTests(CryptoIsolationMixin, TestCase):
    def setUp(self):
        super().setUp()
        admin_user = User.objects.create_superuser("secretsadmin_x", password="ad-pass")
        self.client.force_login(admin_user)
        self.inbox = Inbox.objects.create(
            name="Support", email_address="s@x.com", smtp_password="s3cret", imap_password="i3cret"
        )

    def _change_data(self, **overrides):
        data = {
            "name": self.inbox.name,
            "email_address": self.inbox.email_address,
            "is_default": "on",
            "active": "on",
            "smtp_host": "mail.x.com",
            "smtp_port": "587",
            "smtp_username": "user",
            "smtp_password": "",
            "smtp_use_tls": "on",
            "imap_host": "",
            "imap_port": "993",
            "imap_username": "",
            "imap_password": "",
            "imap_use_ssl": "on",
            "imap_folder": "INBOX",
            "signature": "",
            "last_poll_status": "",
            "last_seen_uid": "0",
            # Admin splits raw DateTimeFields into separate date/time parts.
            "created_at_0": "2026-01-01",
            "created_at_1": "00:00:00",
            "_save": "Save",
        }
        data.update(overrides)
        return data

    def test_password_fields_not_in_list_display(self):
        for field in ("smtp_password", "imap_password"):
            self.assertNotIn(field, InboxAdmin.list_display)

    def test_change_page_never_renders_the_password(self):
        url = f"/admin/inbox/inbox/{self.inbox.pk}/change/"
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("s3cret", page.content.decode())
        self.assertIn('type="password"', page.content.decode())

    def test_blank_password_on_admin_save_keeps_stored_value(self):
        url = f"/admin/inbox/inbox/{self.inbox.pk}/change/"
        response = self.client.post(url, self._change_data())
        self.assertEqual(response.status_code, 302, response.content)
        self.inbox.refresh_from_db()
        self.assertEqual(self.inbox.smtp_password, "s3cret")
        self.assertEqual(self.inbox.imap_password, "i3cret")

    def test_new_password_via_admin_is_stored_encrypted(self):
        url = f"/admin/inbox/inbox/{self.inbox.pk}/change/"
        response = self.client.post(url, self._change_data(smtp_password="rotated"))
        self.assertEqual(response.status_code, 302, response.content)
        self.assertEqual(self.raw_password(self.inbox.pk, "smtp_password")[:5], crypto.PREFIX)
        self.inbox.refresh_from_db()
        self.assertEqual(self.inbox.smtp_password, "rotated")


class EnvKeyTests(CryptoIsolationMixin, TestCase):
    def test_env_key_wins_over_file(self):
        with patch.dict("os.environ", {"JACKIL_ENCRYPTION_KEY": Fernet.generate_key().decode()}):
            crypto.clear_key_cache()
            inbox = Inbox.objects.create(
                name="Env", email_address="env@x.com", smtp_password="hunter2"
            )
            raw = self.raw_password(inbox.pk, "smtp_password")
        self.assertTrue(raw.startswith(crypto.PREFIX))
        self.assertEqual(crypto.decrypt_text(raw), "hunter2")
        self.assertFalse((self.data_dir / "encryption_key").exists())


class EncryptMailboxPasswordsMigrationTests(CryptoIsolationMixin, TransactionTestCase):
    """TransactionTestCase: SQLite's schema editor needs FK checks switched
    off, which is impossible inside the plain-TestCase transaction."""

    def test_migration_encrypts_existing_plaintext_rows(self):
        executor = MigrationExecutor(connection)
        old_state = executor.loader.project_state(("inbox", "0002_poll_lock_and_failures"))
        executor.migrate([("inbox", "0002_poll_lock_and_failures")])
        # migrate() leaves the loader stale; without this the forward plan
        # below is empty and RunPython never runs.
        executor.loader.build_graph()
        try:
            legacy_inbox = old_state.apps.get_model("inbox", "Inbox")
            pk = legacy_inbox.objects.create(
                name="Legacy",
                email_address="legacy@x.com",
                smtp_password="plain123",
                imap_password="imapplain",
            ).pk
            # The historical field is a plain CharField: the row is plaintext.
            self.assertEqual(self.raw_password(pk, "smtp_password"), "plain123")
            executor.migrate([("inbox", "0003_encrypt_mailbox_passwords")])
            sql = f"SELECT smtp_password, imap_password FROM {Inbox._meta.db_table} WHERE id = %s"
            with connection.cursor() as cur:
                cur.execute(sql, [pk])
                raw_smtp, raw_imap = cur.fetchone()
            self.assertTrue(raw_smtp.startswith(crypto.PREFIX))
            self.assertTrue(raw_imap.startswith(crypto.PREFIX))
            self.assertEqual(crypto.decrypt_text(raw_smtp), "plain123")
            self.assertEqual(crypto.decrypt_text(raw_imap), "imapplain")
        finally:
            # Leave every app at its latest migration even if an assert failed:
            # going back unapplied whatever depends on the inbox too.
            executor.loader.build_graph()
            executor.migrate(executor.loader.graph.leaf_nodes())


class KeyFilePlacementTests(TestCase):
    def setUp(self):
        self.data_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.data_dir, True)
        override = override_settings(DATA_DIR=self.data_dir)
        override.enable()
        self.addCleanup(override.disable)
        crypto.clear_key_cache()
        self.addCleanup(crypto.clear_key_cache)

    def test_no_key_file_in_a_directory_that_dies_with_the_container(self):
        with patch.dict("os.environ", {}, clear=False) as env:
            env.pop("JACKIL_DATA_DIR", None)
            env.pop("JACKIL_ENCRYPTION_KEY", None)
            token = crypto.encrypt_text("hunter2")
        self.assertFalse((self.data_dir / "encryption_key").exists())
        # It fell back to the SECRET_KEY-derived key, which a new container has too.
        crypto.clear_key_cache()
        self.assertEqual(crypto.decrypt_text(token), "hunter2")

    def test_a_named_data_dir_gets_a_key_file(self):
        with patch.dict("os.environ", {"JACKIL_DATA_DIR": str(self.data_dir)}) as env:
            env.pop("JACKIL_ENCRYPTION_KEY", None)
            crypto.encrypt_text("hunter2")
        self.assertTrue((self.data_dir / "encryption_key").exists())

    def test_the_key_file_appears_only_once_it_is_whole(self):
        path = self.data_dir / "encryption_key"
        seen = []
        real_fdopen = crypto.os.fdopen

        def watching_fdopen(fd, *args, **kwargs):
            handle = real_fdopen(fd, *args, **kwargs)
            real_write = handle.write

            def write(data):
                seen.append(path.exists())  # what another worker would see now
                return real_write(data)

            handle.write = write
            return handle

        with patch.object(crypto.os, "fdopen", watching_fdopen):
            write_key_file(path, Fernet.generate_key())
        self.assertEqual(seen, [False])
        self.assertTrue(path.exists())

    def test_a_second_worker_gets_the_first_workers_key_whole(self):
        first = Fernet.generate_key()
        write_key_file(self.data_dir / "encryption_key", first)
        with self.assertRaises(FileExistsError):
            write_key_file(self.data_dir / "encryption_key", Fernet.generate_key())
        self.assertEqual((self.data_dir / "encryption_key").read_bytes(), first)
        self.assertEqual(stat.S_IMODE((self.data_dir / "encryption_key").stat().st_mode), 0o600)
        self.assertEqual(sorted(p.name for p in self.data_dir.iterdir()), ["encryption_key"])
