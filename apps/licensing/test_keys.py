"""Which SQSY signing key Jackil trusts, depending on how it is built.

Besides the rule itself, this covers the artifacts that decide which side of
the rule a deployment lands on: the ``RELEASE_BUILD`` marker the published
image carries, and the environment the bundled compose file gives a container.
"""

import base64
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.licensing import keys

REPO_ROOT = Path(__file__).resolve().parents[2]
#: Where the image puts the app, and where its marker therefore sits.
IMAGE_DIR = "/app"
#: A key an operator could hand the container to sign themselves a licence.
OPERATOR_KEY = "HDIgZGVtby1rZXktaXMtbm90LXRoZS1zcXN5LW9uZQ=="


#: A key the settings import in ``trusted_key_for_tree`` accepts with DEBUG off
#: (config/secrets.py refuses anything shorter). Not a secret; CI values only.
TEST_SECRET_KEY = "test-" + "k" * 50


def trusted_key_for_tree(base_dir: Path, env: dict[str, str]) -> str:
    """``settings.JACKIL_LICENSE_PUBLIC_KEY``, as a fresh process would build it.

    Uses the real ``config/settings.py`` on a copy of this tree rooted at
    ``base_dir``, which is how the image lays itself out: BASE_DIR is settings'
    parent's parent, so its marker sits at /app/RELEASE_BUILD beside /app/config.
    """
    process = subprocess.run(
        [
            sys.executable,
            "-c",
            "import django;"
            "from django.conf import settings;"
            "django.setup();"
            "print(settings.JACKIL_LICENSE_PUBLIC_KEY)",
        ],
        cwd=base_dir,
        env={
            "PATH": os.defpath,
            "PYTHONPATH": str(base_dir),
            "DJANGO_SETTINGS_MODULE": "config.settings",
            **env,
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if process.returncode != 0:
        raise AssertionError(f"settings could not be built: {process.stderr}")
    return process.stdout.strip()


def image_tree(*, release_build: bool) -> tuple[Path, tempfile.TemporaryDirectory]:
    """A throwaway tree with what the image holds: config, apps, maybe the marker."""
    sandbox = tempfile.TemporaryDirectory()
    root = Path(sandbox.name) / "app"
    for name in ("config", "apps"):
        shutil.copytree(REPO_ROOT / name, root / name, ignore=shutil.ignore_patterns("__pycache__"))
    if release_build:
        (root / keys.RELEASE_MARKER).touch()
    return root, sandbox


def compose_environment() -> dict[str, str]:
    """The variables the development compose file sets for the container."""
    web = (REPO_ROOT / "docker-compose.dev.yml").read_text(encoding="utf-8").split("  db:")[0]
    block = web.split("environment:")[1].split("depends_on:")[0]
    entries = [
        line.strip()[2:]
        for line in block.splitlines()
        if line.strip().startswith("- ") and not line.strip().startswith("- #")
    ]
    return {e.split("=", 1)[0]: e.split("=", 1)[1] for e in entries if "=" in e}


class TrustedPublicKeyTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)

    def test_a_release_build_ignores_the_env_key(self):
        (self.base / keys.RELEASE_MARKER).write_text("", encoding="utf-8")

        self.assertEqual(
            keys.trusted_public_key(
                self.base, debug=True, environ={keys.PUBLIC_KEY_ENV_VAR: "abc"}
            ),
            keys.PRODUCTION_PUBLIC_KEY,
        )

    def test_a_release_build_has_a_real_key_of_its_own(self):
        # Empty would make every paid licence invalid; the development key would
        # accept licences anyone with the development seed can sign.
        key = base64.b64decode(keys.PRODUCTION_PUBLIC_KEY, validate=True)
        self.assertEqual(len(key), 32)
        self.assertNotEqual(keys.PRODUCTION_PUBLIC_KEY, keys.DEV_PUBLIC_KEY)

    def test_a_source_checkout_uses_the_env_key(self):
        self.assertEqual(
            keys.trusted_public_key(
                self.base, debug=False, environ={keys.PUBLIC_KEY_ENV_VAR: " abc "}
            ),
            "abc",
        )

    def test_a_debug_checkout_falls_back_to_the_development_key(self):
        self.assertEqual(
            keys.trusted_public_key(self.base, debug=True, environ={}), keys.DEV_PUBLIC_KEY
        )

    def test_a_plain_source_checkout_trusts_nothing(self):
        self.assertEqual(keys.trusted_public_key(self.base, debug=False, environ={}), "")


class PublishedImageTests(SimpleTestCase):
    """Without the marker in the image, none of the rule above protects it."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # Two trees stand in for the two images a build can produce; building
        # one per test would copy the app four times over.
        cls.marked, marked_box = image_tree(release_build=True)
        cls.unmarked, unmarked_box = image_tree(release_build=False)
        cls.addClassCleanup(marked_box.cleanup)
        cls.addClassCleanup(unmarked_box.cleanup)

    def test_the_dockerfile_marks_the_image_a_release_build_after_copying_the_app(self):
        instructions = [
            line.strip()
            for line in (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("#")
        ]
        marker = f"RUN touch {IMAGE_DIR}/{keys.RELEASE_MARKER}"

        self.assertIn(marker, instructions)
        # There is no app to mark before it is copied.
        self.assertLess(instructions.index("COPY . ."), instructions.index(marker))

    def test_the_image_reports_itself_a_release_build_to_its_environment(self):
        env = {"SECRET_KEY": TEST_SECRET_KEY, keys.PUBLIC_KEY_ENV_VAR: OPERATOR_KEY}

        self.assertEqual(trusted_key_for_tree(self.marked, env), keys.PRODUCTION_PUBLIC_KEY)

    def test_an_image_without_the_marker_takes_the_key_it_is_handed(self):
        # What the published image did before it carried the marker.
        env = {"SECRET_KEY": TEST_SECRET_KEY, "DEBUG": "0", keys.PUBLIC_KEY_ENV_VAR: OPERATOR_KEY}

        self.assertEqual(trusted_key_for_tree(self.unmarked, env), OPERATOR_KEY)

    def test_the_marker_outranks_a_debug_build(self):
        # So compose's DEBUG=1 cannot reopen the environment key in an image.
        env = {"SECRET_KEY": TEST_SECRET_KEY, "DEBUG": "1", keys.PUBLIC_KEY_ENV_VAR: OPERATOR_KEY}

        self.assertEqual(trusted_key_for_tree(self.marked, env), keys.PRODUCTION_PUBLIC_KEY)


class BundledComposeTests(SimpleTestCase):
    """The compose files published with the repo must not hand out a signing key."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # A checkout: the development file mounts the source tree over /app, so no
        # marker is in play here.
        self.base = Path(self.tmp.name)
        # DEV_PUBLIC_KEY is what a debug checkout with no key would fall back
        # to; the file under test must not be what hands out any key at all.
        self.patcher = patch.object(keys, "DEV_PUBLIC_KEY", "")
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_the_compose_file_sets_no_signing_key_for_the_container(self):
        env = compose_environment()

        self.assertIn("JACKIL_DEBUG", env)
        self.assertNotIn(keys.PUBLIC_KEY_ENV_VAR, env)

    def test_the_production_files_name_no_signing_key(self):
        for name in ("docker-compose.yml", ".env.example"):
            text = (REPO_ROOT / name).read_text(encoding="utf-8")
            self.assertNotIn(keys.PUBLIC_KEY_ENV_VAR, text, name)

    def test_the_compose_environment_names_nothing_a_checkout_would_trust(self):
        # The development file mounts this source tree over /app, so no marker is
        # in play; whatever else it sets, a checkout gets no key from it — not
        # even the development one a debug build would otherwise fall back to.
        env = compose_environment()

        self.assertEqual(
            keys.trusted_public_key(self.base, debug=bool(env["JACKIL_DEBUG"]), environ=env),
            "",
        )
