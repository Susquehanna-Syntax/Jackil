"""Settings answer to their JACKIL_ names and, for now, to the old ones."""

import json
import os
import subprocess
import sys
from unittest.mock import patch

from django.conf import settings
from django.test import SimpleTestCase

from config.env import RENAMED, env, warn_about_old_names

SNIPPET = """
import json
from config import settings as s
db = s.DATABASES["default"]
print(json.dumps([s.DEBUG, s.SECRET_KEY, s.ALLOWED_HOSTS, s.TRUST_PROXY,
                  db["HOST"], db["NAME"], db["USER"], db["PASSWORD"], db["PORT"]]))
"""
KEY = "k" * 64
VALUES = {
    "JACKIL_DEBUG": "0",
    "JACKIL_SECRET_KEY": KEY,
    "JACKIL_ALLOWED_HOSTS": "a.example,b.example",
    "JACKIL_TRUST_PROXY": "1",
    "JACKIL_DB_HOST": "dbhost",
    "JACKIL_DB_NAME": "dbname",
    "JACKIL_DB_USER": "dbuser",
    "JACKIL_DB_PASSWORD": "dbpass",
    "JACKIL_DB_PORT": "5433",
}
LOADED = [False, KEY, ["a.example", "b.example"], True]
LOADED += ["dbhost", "dbname", "dbuser", "dbpass", "5433"]


def load_settings(values):
    """The settings a fresh process builds from *values*, and what it logged."""
    names = {*RENAMED, *RENAMED.values(), "USE_SQLITE"}
    child = {k: v for k, v in os.environ.items() if k not in names}
    done = subprocess.run(
        [sys.executable, "-c", SNIPPET],
        capture_output=True,
        text=True,
        env={**child, **values},
        cwd=settings.BASE_DIR,
        timeout=60,
        check=True,
    )
    return json.loads(done.stdout), done.stderr


class SettingNamesTests(SimpleTestCase):
    def test_every_setting_loads_under_its_new_name_without_a_warning(self):
        self.assertEqual(load_settings(VALUES), (LOADED, ""))

    def test_every_setting_loads_under_its_old_name_with_one_warning(self):
        loaded, logged = load_settings({old: VALUES[new] for old, new in RENAMED.items()})
        self.assertEqual(loaded, LOADED)
        self.assertEqual(len(logged.splitlines()), 1)
        for old, new in RENAMED.items():
            self.assertIn(f"{old} is now {new}", logged)
        self.assertNotIn("dbpass", logged)

    def test_the_new_name_wins_unless_it_is_empty(self):
        with patch.dict(os.environ, {"JACKIL_DB_USER": "new", "DB_USER": "old"}):
            self.assertEqual(env("JACKIL_DB_USER", "jackil"), "new")
            with self.assertNoLogs("config.env"):
                with patch("config.env.RENAMED", {"DB_USER": "JACKIL_DB_USER"}):
                    warn_about_old_names()
        # An upgraded .env: the new line copied empty, the old value still there.
        with patch.dict(os.environ, {"JACKIL_DB_USER": "", "DB_USER": "old"}):
            self.assertEqual(env("JACKIL_DB_USER", "jackil"), "old")
        with patch.dict(os.environ, {"JACKIL_DB_USER": "", "DB_USER": ""}):
            self.assertEqual(env("JACKIL_DB_USER", "jackil"), "jackil")

    def test_values_are_cast(self):
        with patch.dict(os.environ, {"JACKIL_DEBUG": "false"}):
            self.assertIs(env("JACKIL_DEBUG", True, bool), False)
