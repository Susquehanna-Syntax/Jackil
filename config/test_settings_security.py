import json
import logging
import os
import subprocess
import sys
from pathlib import Path

from django.test import SimpleTestCase

from config.settings import secure_cookies_default

BASE_DIR = Path(__file__).resolve().parent.parent

# Env names config/settings.py reads for the security/logging behaviour
# under test. Child processes start with these cleared so the tests see
# the module's own defaults, then set exactly the names they care about.
GOVERNED_ENV = {
    "DEBUG",
    "JACKIL_DEBUG",
    "SECRET_KEY",
    "JACKIL_SECRET_KEY",
    "ALLOWED_HOSTS",
    "JACKIL_ALLOWED_HOSTS",
    "TRUST_X_FORWARDED_PROTO",
    "JACKIL_TRUST_PROXY",
    "DB_HOST",
    "JACKIL_DB_HOST",
    "DB_NAME",
    "JACKIL_DB_NAME",
    "DB_USER",
    "JACKIL_DB_USER",
    "DB_PASSWORD",
    "JACKIL_DB_PASSWORD",
    "DB_PORT",
    "JACKIL_DB_PORT",
    "SECURE_COOKIES",
    "HSTS_SECONDS",
    "HSTS_INCLUDE_SUBDOMAINS",
    "DB_CONN_MAX_AGE",
    "LOG_LEVEL",
    "USE_SQLITE",
}

SNIPPET = """
import json
import config.settings as s
print(json.dumps({
    "session_secure": s.SESSION_COOKIE_SECURE,
    "csrf_secure": s.CSRF_COOKIE_SECURE,
    "hsts_seconds": s.SECURE_HSTS_SECONDS,
    "hsts_subdomains": s.SECURE_HSTS_INCLUDE_SUBDOMAINS,
    "conn_max_age": s.DATABASES["default"].get("CONN_MAX_AGE"),
    "root_level": s.LOGGING["root"]["level"],
}))
"""


def import_settings(**env):
    """Import config.settings in a fresh interpreter with the given env."""
    child_env = {k: v for k, v in os.environ.items() if k not in GOVERNED_ENV}
    child_env["USE_SQLITE"] = "1"
    # A non-DEBUG settings import now demands a real key (config/secrets.py),
    # and these children clear DEBUG, so "test" would stop the import.
    child_env["SECRET_KEY"] = "test-" + "k" * 50
    child_env.update({k: str(v) for k, v in env.items()})
    result = subprocess.run(
        [sys.executable, "-c", SNIPPET],
        capture_output=True,
        text=True,
        env=child_env,
        cwd=BASE_DIR,
        timeout=60,
    )
    if result.returncode != 0:
        raise AssertionError(f"settings import failed:\n{result.stderr}")
    return json.loads(result.stdout)


class SecureCookiesDefaultTests(SimpleTestCase):
    def test_secure_cookies_default_follows_debug(self):
        self.assertIs(secure_cookies_default(False), True)

    def test_secure_cookies_default_off_in_debug(self):
        self.assertIs(secure_cookies_default(True), False)


class CookieFlagTests(SimpleTestCase):
    def test_session_and_csrf_cookie_flags_match(self):
        from django.conf import settings

        self.assertEqual(settings.SESSION_COOKIE_SECURE, settings.CSRF_COOKIE_SECURE)
        # cast=bool must yield real booleans, not the raw env strings.
        self.assertIsInstance(settings.SESSION_COOKIE_SECURE, bool)
        self.assertIsInstance(settings.CSRF_COOKIE_SECURE, bool)

    def test_cookies_secure_when_debug_off(self):
        values = import_settings(DEBUG="false")
        self.assertIs(values["session_secure"], True)
        self.assertIs(values["csrf_secure"], True)

    def test_cookies_insecure_in_debug(self):
        values = import_settings(DEBUG="true")
        self.assertIs(values["session_secure"], False)
        self.assertIs(values["csrf_secure"], False)

    def test_secure_cookies_env_forces_on_in_debug(self):
        values = import_settings(DEBUG="true", SECURE_COOKIES="true")
        self.assertIs(values["session_secure"], True)
        self.assertIs(values["csrf_secure"], True)

    def test_secure_cookies_env_forces_off_outside_debug(self):
        values = import_settings(DEBUG="false", SECURE_COOKIES="false")
        self.assertIs(values["session_secure"], False)
        self.assertIs(values["csrf_secure"], False)


class HstsTests(SimpleTestCase):
    def test_hsts_off_unless_seconds_set(self):
        values = import_settings(DEBUG="false")
        self.assertEqual(values["hsts_seconds"], 0)
        self.assertIs(values["hsts_subdomains"], False)

    def test_hsts_env_opt_in(self):
        values = import_settings(
            DEBUG="false", HSTS_SECONDS="31536000", HSTS_INCLUDE_SUBDOMAINS="true"
        )
        self.assertEqual(values["hsts_seconds"], 31536000)
        self.assertIs(values["hsts_subdomains"], True)


class ConnectionReuseTests(SimpleTestCase):
    def test_sqlite_does_not_reuse_connections(self):
        values = import_settings(USE_SQLITE="true")
        self.assertIsNone(values["conn_max_age"])

    def test_sqlite_ignores_db_conn_max_age(self):
        values = import_settings(USE_SQLITE="true", DB_CONN_MAX_AGE="300")
        self.assertIsNone(values["conn_max_age"])

    def test_postgres_reuses_connections_by_default(self):
        values = import_settings(USE_SQLITE="false")
        self.assertEqual(values["conn_max_age"], 60)

    def test_postgres_conn_max_age_env_override(self):
        values = import_settings(USE_SQLITE="false", DB_CONN_MAX_AGE="300")
        self.assertEqual(values["conn_max_age"], 300)


class LoggingConfigTests(SimpleTestCase):
    def test_logging_config_has_console_handler(self):
        from django.conf import settings

        handler = settings.LOGGING["handlers"]["console"]
        self.assertEqual(handler["class"], "logging.StreamHandler")
        self.assertEqual(handler["stream"], "ext://sys.stdout")
        self.assertIn("console", settings.LOGGING["root"]["handlers"])

    def test_console_handler_logs_to_stdout(self):
        # settings.LOGGING is applied by django.setup(); the live root
        # logger must actually write to stdout, not just the config dict.
        stdout_handlers = [
            h
            for h in logging.getLogger().handlers
            if isinstance(h, logging.StreamHandler) and h.stream is sys.stdout
        ]
        self.assertTrue(stdout_handlers)
        self.assertEqual(logging.getLogger("apps").level, logging.INFO)
        self.assertEqual(logging.getLogger("django.request").level, logging.WARNING)

    def test_root_level_follows_log_level(self):
        self.assertEqual(import_settings()["root_level"], "INFO")
        self.assertEqual(import_settings(LOG_LEVEL="WARNING")["root_level"], "WARNING")
