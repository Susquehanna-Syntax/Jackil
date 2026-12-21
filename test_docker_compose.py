"""Static checks for the shipped compose files (issue #9 split: production
default, dev in docker-compose.dev.yml). The files are not unit-testable, so
these assert the invariants their comments and the README promise."""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROD = (ROOT / "docker-compose.yml").read_text()
DEV = (ROOT / "docker-compose.dev.yml").read_text()
ENV_EXAMPLE = (ROOT / ".env.example").read_text()
README = (ROOT / "README.md").read_text()


def service_block(text, name):
    """The lines of one service block, from its key to the next same-indent key."""
    lines = text.splitlines()
    out = []
    keep = False
    for line in lines:
        if re.match(rf"^  {name}:\s*$", line):
            keep = True
            continue
        if keep and re.match(r"^  \w[\w-]*:\s*$", line):
            break
        if keep:
            out.append(line)
    return "\n".join(out)


class ProductionComposeTests(unittest.TestCase):
    def test_pulls_published_image_and_never_builds(self):
        self.assertIn("image: susquehannasyntax/jackil:${JACKIL_TAG:-latest}", PROD)
        self.assertNotIn("build:", PROD)
        self.assertNotIn("version:", PROD)

    def test_no_source_mount_and_no_published_database_port(self):
        self.assertNotIn(".:/app", PROD)
        self.assertNotIn("5432", PROD)

    def test_web_takes_secrets_from_env_file_only(self):
        self.assertIn("env_file: .env", service_block(PROD, "web"))
        self.assertNotIn("SECRET_KEY", service_block(PROD, "web"))

    def test_web_port_is_configurable(self):
        self.assertIn('"${WEB_PORT:-8000}:8000"', PROD)

    def test_the_app_and_the_database_share_one_password(self):
        # A second variable that has to match is a start-up failure waiting.
        self.assertNotIn("\nDB_PASSWORD=", ENV_EXAMPLE)
        self.assertNotIn("\nJACKIL_DB_PASSWORD=", ENV_EXAMPLE)
        web = service_block(PROD, "web")
        self.assertRegex(web, r"JACKIL_DB_PASSWORD: \$\{POSTGRES_PASSWORD:\?.*\.env\}")
        self.assertIn("environment: *database", service_block(PROD, "scheduler"))

    def test_the_example_env_is_safe_as_it_stands(self):
        self.assertRegex(ENV_EXAMPLE, r"(?m)^JACKIL_DEBUG=0$")
        self.assertRegex(ENV_EXAMPLE, r"(?m)^SECURE_COOKIES=1$")

    def test_web_healthcheck_reads_the_login_page(self):
        block = service_block(PROD, "web")
        self.assertIn("'127.0.0.1', 8000", block)
        self.assertIn("/accounts/login/", block)
        self.assertIn("- python", block)

    def test_database_password_is_required(self):
        block = service_block(PROD, "db")
        self.assertRegex(block, r"POSTGRES_PASSWORD=\$\{POSTGRES_PASSWORD:\?.*\.env\}")
        self.assertNotIn("ports:", block)

    def test_db_healthcheck_follows_the_configured_user(self):
        block = service_block(PROD, "db")
        self.assertRegex(block, r"POSTGRES_USER=\$\{JACKIL_DB_USER:-\$\{DB_USER:-jackil\}\}")
        # pg_isready must watch the user compose actually created, not a literal.
        self.assertRegex(block, r"pg_isready -U \$\{JACKIL_DB_USER:-\$\{DB_USER:-jackil\}\}")

    def test_media_root_is_persisted(self):
        web = service_block(PROD, "web")
        self.assertIn("media_volume:/app/media", web)  # MEDIA_ROOT = BASE_DIR / "media"
        # Gathered on every start. The old root-owned volume would stop the
        # non-root image from doing that.
        self.assertNotIn("/app/staticfiles", PROD)
        declared = PROD.rsplit("\nvolumes:\n", 1)[-1]
        for volume in ("postgres_data", "media_volume", "app_data"):
            self.assertIn(f"  {volume}:", declared, volume)

    def test_every_service_restarts(self):
        for name in ("web", "scheduler", "db"):
            self.assertIn("restart: unless-stopped", service_block(PROD, name), name)

    def test_scheduler_service_is_carried_over(self):
        block = service_block(PROD, "scheduler")
        self.assertIn('command: ["python", "manage.py", "run_scheduler"]', block)
        self.assertIn("env_file: .env", block)
        self.assertIn("media_volume:/app/media", block)
        # Without the key in /app/data the scheduler cannot read mailbox passwords.
        self.assertIn("app_data:/app/data", block)


class DevComposeTests(unittest.TestCase):
    def test_dev_file_is_the_old_setup_minus_version(self):
        self.assertNotIn("version:", DEV)
        self.assertIn("build: .", DEV)
        self.assertIn(".:/app", DEV)  # the dev source mount
        self.assertIn("JACKIL_DEBUG=1", DEV)
        self.assertIn("JACKIL_SECRET_KEY=dev-only-not-secret", DEV)
        self.assertIn('"127.0.0.1:5432:5432"', DEV)  # its password is public
        self.assertIn('command: ["python", "manage.py", "run_scheduler"]', DEV)


class EnvExampleTests(unittest.TestCase):
    def test_lists_the_documented_variables(self):
        for key in (
            "JACKIL_TAG",
            "WEB_PORT",
            "JACKIL_SECRET_KEY",
            "JACKIL_ALLOWED_HOSTS",
            "POSTGRES_PASSWORD",
        ):
            self.assertRegex(ENV_EXAMPLE, rf"(?m)^{key}=", key)
        self.assertRegex(ENV_EXAMPLE, r"(?m)^#?\s*CSRF_TRUSTED_ORIGINS=")

    def test_local_dotenv_is_not_committed(self):
        ignore = (ROOT / ".gitignore").read_text().splitlines()
        self.assertIn(".env", ignore)


class ReadmeTests(unittest.TestCase):
    def test_documents_both_ways_to_run(self):
        self.assertIn("cp .env.example .env", README)
        self.assertIn("docker compose -f docker-compose.dev.yml up", README)
        self.assertIn("Run in production", README)


if __name__ == "__main__":
    unittest.main()
