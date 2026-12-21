"""Where ``SECRET_KEY`` comes from, and files that hold a generated key.

Imported by ``config/settings.py``, so nothing here may read the settings.
"""

import os
import secrets
import tempfile
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

DEV_KEY = "django-insecure-dev-key-change-in-production"
INSECURE_PREFIX = "django-insecure-"
MIN_LENGTH = 50
KEY_FILENAME = "secret_key"

NEW_KEY_COMMAND = 'python3 -c "import secrets; print(secrets.token_urlsafe(64))"'


def durable(directory: Path) -> bool:
    """Whether a file written to *directory* survives a new container."""
    return bool(os.environ.get("JACKIL_DATA_DIR")) or os.path.ismount(directory)


def can_keep_a_key(directory: Path) -> bool:
    return directory.is_dir() and os.access(directory, os.W_OK) and durable(directory)


def write_key_file(path: Path, key: bytes) -> None:
    """Publish *key* at *path* whole, or raise FileExistsError.

    The key is written to a private temporary file first and then linked into
    place, so another process never reads a half-written key."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(key)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)  # mkstemp already uses 600; the umask cannot widen it
        os.link(tmp, path)
    finally:
        os.unlink(tmp)


def require_secure_secret_key(secret_key: str) -> str:
    """The key, if a server may sign with it; otherwise refuse to start."""
    if len(secret_key) >= MIN_LENGTH and not secret_key.startswith(INSECURE_PREFIX):
        return secret_key
    raise ImproperlyConfigured(
        f"JACKIL_SECRET_KEY is shorter than {MIN_LENGTH} characters or a development key. "
        f"Make a new one with: {NEW_KEY_COMMAND}\n"
        "If this Jackil already holds data, also set JACKIL_SECRET_KEY_FALLBACKS to the old key: "
        "two-factor sign-in and stored passwords were encrypted with it.\n"
        "On a development machine, set JACKIL_DEBUG=1 instead."
    )


def load_secret_key(configured: str, *, debug: bool, data_dir: Path) -> str:
    """``SECRET_KEY`` from the environment, or one kept in *data_dir*.

    A server without one gets a generated key on its first start. It is read
    here rather than exported by the entrypoint, so the scheduler and
    ``docker compose exec`` commands find the same key.
    """
    if debug:
        return configured or DEV_KEY
    if configured:
        return require_secure_secret_key(configured)
    path = data_dir / KEY_FILENAME
    if not path.exists():
        if not can_keep_a_key(data_dir):
            raise ImproperlyConfigured(
                f"JACKIL_SECRET_KEY is not set, and {data_dir} is not a volume that could keep a "
                f"generated one. Set it to the output of: {NEW_KEY_COMMAND}\n"
                "On a development machine, set JACKIL_DEBUG=1 instead."
            )
        try:
            write_key_file(path, secrets.token_urlsafe(64).encode())
        except FileExistsError:
            pass  # web and the scheduler started together; use the first key
    return require_secure_secret_key(path.read_text().strip())
