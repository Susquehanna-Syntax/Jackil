"""Secrets at rest (issue #12): Fernet encryption for stored credentials.

``encrypt_text`` / ``decrypt_text`` and ``EncryptedCharField`` keep mailbox
passwords (and later the secrets from issues #42 and #46) as
``enc1:<fernet token>`` so a database backup does not yield working
credentials.

Key resolution, in order:

1. the ``JACKIL_ENCRYPTION_KEY`` environment variable (a Fernet key);
2. ``<DATA_DIR>/encryption_key`` — generated with mode 600 on first use when
   ``DATA_DIR`` exists, is writable and will outlive the process: a volume
   (a mount point) or a directory named by ``JACKIL_DATA_DIR``. A key written
   into a container's own filesystem would vanish with the container, and
   every stored password with it;
3. derived from ``settings.SECRET_KEY`` (fallback for dev and read-only
   volumes).

The SECRET_KEY derivation mirrors ``apps/mfa/models.py`` but uses the domain
prefix ``b"jackil-secrets:"`` instead of ``b"sqsy-mfa:"``, so the two key
spaces never collide. ``decrypt_text`` also tries the SECRET_KEY-derived key
so data written before a dedicated key existed stays readable;
``encrypt_text`` always uses the active key. A plaintext that itself begins
with ``enc1:`` is indistinguishable from ciphertext and will fail to
decrypt.
"""

import base64
import hashlib
import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db import models

PREFIX = "enc1:"
KEY_FILENAME = "encryption_key"

_ACTIVE_FERNET = None
_LEGACY_FERNET = None


def _secret_key_derived_key() -> bytes:
    return base64.urlsafe_b64encode(
        hashlib.sha256(b"jackil-secrets:" + settings.SECRET_KEY.encode()).digest()
    )


def _key_file_path() -> Path:
    return Path(settings.DATA_DIR) / KEY_FILENAME


def _durable(directory: Path) -> bool:
    """Whether a file written to *directory* survives a new container."""
    return bool(os.environ.get("JACKIL_DATA_DIR")) or os.path.ismount(directory)


def _write_key_file(path: Path, key: bytes) -> None:
    """Publish *key* at *path* whole, or raise FileExistsError.

    The key is written to a private temporary file first and then linked into
    place, so another worker never reads a half-written key."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".encryption_key.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(key)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)  # mkstemp already uses 600; the umask cannot widen it
        os.link(tmp, path)
    finally:
        os.unlink(tmp)


def _resolve_active_key() -> bytes:
    env_key = os.environ.get("JACKIL_ENCRYPTION_KEY")
    if env_key:
        return env_key.encode()
    path = _key_file_path()
    if path.exists():
        return path.read_bytes().strip()
    if path.parent.is_dir() and os.access(path.parent, os.W_OK) and _durable(path.parent):
        try:
            key = Fernet.generate_key()
            _write_key_file(path, key)
            return key
        except FileExistsError:
            # Another process won the race on first boot; use their key.
            return path.read_bytes().strip()
    return _secret_key_derived_key()


def _active_fernet() -> Fernet:
    global _ACTIVE_FERNET
    if _ACTIVE_FERNET is None:
        _ACTIVE_FERNET = Fernet(_resolve_active_key())
    return _ACTIVE_FERNET


def _legacy_fernet() -> Fernet:
    global _LEGACY_FERNET
    if _LEGACY_FERNET is None:
        _LEGACY_FERNET = Fernet(_secret_key_derived_key())
    return _LEGACY_FERNET


def clear_key_cache() -> None:
    """Forget the memoized keys; needed after changing the env or DATA_DIR."""
    global _ACTIVE_FERNET, _LEGACY_FERNET
    _ACTIVE_FERNET = None
    _LEGACY_FERNET = None


def encrypt_text(value: str) -> str:
    """``"enc1:"`` + Fernet token for non-empty input, ``""`` for empty."""
    if not value:
        return ""
    return PREFIX + _active_fernet().encrypt(value.encode()).decode()


def decrypt_text(value: str) -> str:
    """Inverse of ``encrypt_text``; un-prefixed input is legacy plaintext.

    Raises ``ValueError`` when ``enc1:`` data matches neither the active key
    nor the SECRET_KEY-derived one. The message never includes the value.
    """
    if not value:
        return ""
    if not value.startswith(PREFIX):
        return value
    token = value[len(PREFIX) :].encode()
    for fernet in (_active_fernet(), _legacy_fernet()):
        try:
            return fernet.decrypt(token).decode()
        except InvalidToken:
            continue
    raise ValueError("stored secret could not be decrypted with any known key")


class EncryptedCharField(models.CharField):
    """CharField stored as ``enc1:`` ciphertext, transparent when read.

    ``get_prep_value`` skips values that already carry the prefix, so
    re-saving loaded or pass-through ciphertext cannot double-encrypt it.
    """

    def from_db_value(self, value, expression, connection):
        if value is None:
            return value
        return decrypt_text(value)

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        if isinstance(value, str) and value and not value.startswith(PREFIX):
            value = encrypt_text(value)
        return value
