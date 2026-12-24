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
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.db import models

from .secrets import can_keep_a_key, write_key_file

PREFIX = "enc1:"
KEY_FILENAME = "encryption_key"

_ACTIVE_FERNET = None
_LEGACY_FERNET = None


def _secret_key_derived_key(secret_key: str | None = None) -> bytes:
    secret_key = settings.SECRET_KEY if secret_key is None else secret_key
    return base64.urlsafe_b64encode(
        hashlib.sha256(b"jackil-secrets:" + secret_key.encode()).digest()
    )


def _key_file_path() -> Path:
    return Path(settings.DATA_DIR) / KEY_FILENAME


def _resolve_active_key() -> bytes:
    env_key = os.environ.get("JACKIL_ENCRYPTION_KEY")
    if env_key:
        return env_key.encode()
    path = _key_file_path()
    if path.exists():
        return path.read_bytes().strip()
    if can_keep_a_key(path.parent):
        try:
            key = Fernet.generate_key()
            write_key_file(path, key)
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


def _legacy_fernet() -> MultiFernet:
    """The keys derived from SECRET_KEY and from the ones it replaced."""
    global _LEGACY_FERNET
    if _LEGACY_FERNET is None:
        _LEGACY_FERNET = MultiFernet(
            Fernet(_secret_key_derived_key(key))
            for key in (settings.SECRET_KEY, *settings.SECRET_KEY_FALLBACKS)
        )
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
    nor one derived from SECRET_KEY or SECRET_KEY_FALLBACKS. The message never includes the value.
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
