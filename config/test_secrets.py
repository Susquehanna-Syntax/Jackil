"""Where SECRET_KEY comes from, and what still reads old data after a change."""

import tempfile
from pathlib import Path
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from apps.mfa.models import MfaProfile
from apps.vigil.models import _fernet as vigil_fernet
from config import crypto
from config.secrets import DEV_KEY, load_secret_key

GOOD = "k" * 64


class LoadSecretKeyTests(SimpleTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data_dir = Path(tmp.name)
        self.file = self.data_dir / "secret_key"

    def load(self, configured="", debug=False):
        return load_secret_key(configured, debug=debug, data_dir=self.data_dir)

    def keep_keys_here(self, yes):
        patcher = patch("config.secrets.durable", return_value=yes)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_server_refuses_a_weak_key_and_says_how_to_keep_its_data(self):
        for weak in ("x" * 49, "django-insecure-" + "a" * 50):
            with self.subTest(key=weak):
                with self.assertRaisesMessage(ImproperlyConfigured, "JACKIL_SECRET_KEY_FALLBACKS"):
                    self.load(weak)
        self.assertEqual(self.load(GOOD), GOOD)
        self.assertFalse(self.file.exists())

    def test_debug_takes_any_key_or_none(self):
        self.assertEqual(self.load("short", debug=True), "short")
        self.assertEqual(self.load(debug=True), DEV_KEY)

    def test_a_key_is_made_once_and_read_by_every_later_process(self):
        self.keep_keys_here(True)
        first = self.load()
        self.assertGreaterEqual(len(first), 50)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.load(), first)
        self.assertEqual([p.name for p in self.data_dir.iterdir()], ["secret_key"])

    def test_two_processes_starting_together_share_one_key(self):
        self.keep_keys_here(True)
        self.file.write_text(GOOD)
        exists = [False, True]
        with patch.object(Path, "exists", side_effect=lambda: exists.pop(0)):
            self.assertEqual(self.load(), GOOD)

    def test_no_key_is_made_where_it_would_be_lost(self):
        self.keep_keys_here(False)
        with self.assertRaisesMessage(ImproperlyConfigured, "JACKIL_SECRET_KEY is not set"):
            self.load()
        self.assertFalse(self.file.exists())


class ChangedSecretKeyTests(SimpleTestCase):
    """Data written under the old key stays readable with it as a fallback."""

    def setUp(self):
        self.addCleanup(crypto.clear_key_cache)
        with self.on(SECRET_KEY="old"):
            profile = MfaProfile(totp_secret="JBSWY3DP")
            self.totp = profile.totp_secret_encrypted
            self.vigil = vigil_fernet().encrypt(b"vigil")
            self.password = crypto.encrypt_text("mailbox")

    def on(self, **values):
        crypto.clear_key_cache()
        return override_settings(DATA_DIR="/nonexistent", **values)

    def test_everything_reads_with_the_fallback_and_nothing_without(self):
        with self.on(SECRET_KEY=GOOD, SECRET_KEY_FALLBACKS=["older", "old"]):
            self.assertEqual(MfaProfile(totp_secret_encrypted=self.totp).totp_secret, "JBSWY3DP")
            self.assertEqual(vigil_fernet().decrypt(self.vigil), b"vigil")
            self.assertEqual(crypto.decrypt_text(self.password), "mailbox")
        with self.on(SECRET_KEY=GOOD), self.assertRaises(ValueError):
            crypto.decrypt_text(self.password)
