"""Token verification + key fetch for the Civil SSO callback."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import time
import urllib.request
from datetime import UTC, datetime
from urllib.parse import urlsplit

import jwt
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.civilsso.models import CachedCivilKey, UsedCivilToken

logger = logging.getLogger("civilsso")

FETCH_TIMEOUT_SECONDS = 5

#: Civil mints 60-second handoff tokens; anything longer-lived is refused.
MAX_TOKEN_LIFETIME_SECONDS = 300
#: Clock skew tolerated between Civil and Jackil.
LEEWAY_SECONDS = 30
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
#: Civil signs a token's header and payload with ML-DSA-65 under this context.
PQ_CONTEXT = b"civil-sso-v1"
_PQ_KEY_BYTES = 1952


def _db_config():
    from apps.civilsso.models import CivilConfig

    try:
        return CivilConfig.current()
    except Exception:  # noqa: BLE001 — pre-migration or DB down: env-only mode
        return None


def civil_url() -> str:
    env = (getattr(settings, "CIVIL_URL", "") or "").rstrip("/")
    if env:
        return env
    cfg = _db_config()
    return cfg.url.rstrip("/") if cfg and cfg.enabled and cfg.url else ""


def app_slug() -> str:
    cfg = _db_config()
    if cfg and cfg.app_slug:
        return cfg.app_slug
    return getattr(settings, "CIVIL_APP_SLUG", "jackil")


def enabled() -> bool:
    return bool(civil_url())


def _fetch_allowed(url: str) -> bool:
    parts = urlsplit(url)
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and (parts.hostname or "") in _LOOPBACK_HOSTS


def get_public_key(*, force_fetch: bool = False) -> str:
    """The cached Civil public key, fetching once on first use.

    The fetch happens at most once per key lifetime — afterwards login
    verification is fully local, so Civil can be down without affecting
    anyone already mapped. An empty return means "can't verify right now":
    the callback fails closed to the normal local login page.
    """
    if not force_fetch:
        cached = CachedCivilKey.current()
        if cached:
            return cached
    url = f"{civil_url()}/api/v1/pubkey/"
    if not _fetch_allowed(url):
        logger.error("refusing to fetch the Civil public key over %s", url)
        return CachedCivilKey.current()
    try:
        with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT_SECONDS) as resp:
            body = json.loads(resp.read().decode())
        pem = body.get("public_key_pem", "")
        pq = _valid_pq_key(body) if pem else ""
    except Exception:  # noqa: BLE001 — any failure = can't verify, not an error page
        logger.exception("could not fetch Civil public key from %s", url)
        return CachedCivilKey.current()
    if pem:
        if not pq and CachedCivilKey.current_pq():
            logger.warning("Civil no longer publishes a post-quantum key; dropping the stored one")
        CachedCivilKey.store(pem, url, pq)
    return pem


def _valid_pq_key(body: dict) -> str:
    """The published ML-DSA-65 key, or "" when Civil publishes none. A key
    that is present but malformed fails the whole fetch rather than being
    silently dropped."""
    raw = body.get("pq_public_key") or ""
    if not raw:
        return ""
    if body.get("pq_algorithm") != "ML-DSA-65":
        raise ValueError(f"unsupported pq_algorithm {body.get('pq_algorithm')!r}")
    if len(base64.b64decode(raw, validate=True)) != _PQ_KEY_BYTES:
        raise ValueError("pq_public_key is not a 1952-byte ML-DSA-65 key")
    return raw


_pq_unavailable_logged = False


def _pq_verifies(token: str, pq_sig: str, pq_key_b64: str) -> bool:
    """Whether ``pq_sig`` is Civil's ML-DSA-65 signature over the token's
    header and payload. Fails closed when this install cannot check it."""
    global _pq_unavailable_logged
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA65PublicKey
    except ImportError:
        if not _pq_unavailable_logged:
            logger.error(
                "a Civil post-quantum key is stored but this cryptography build has no "
                "ML-DSA; Civil sign-in is refused until cryptography is upgraded"
            )
            _pq_unavailable_logged = True
        return False
    if not pq_sig:
        return False
    try:
        signature = base64.urlsafe_b64decode(pq_sig + "=" * (-len(pq_sig) % 4))
        key = MLDSA65PublicKey.from_public_bytes(base64.b64decode(pq_key_b64))
        key.verify(signature, token.strip().rsplit(".", 1)[0].encode("ascii"), PQ_CONTEXT)
    except (InvalidSignature, ValueError, binascii.Error, UnicodeEncodeError):
        return False
    return True


def verify_sso_token(token: str, expected_state: str = "", pq_sig: str = "") -> dict | None:
    """Verify a Civil SSO token locally. None on any failure — the caller
    redirects to the ordinary login page, never an error page.

    Once Civil's post-quantum key is stored, ``pq_sig`` (the redirect's ``pq``
    parameter) must also verify; without a stored key it is ignored, unless
    ``CIVIL_REQUIRE_PQ`` is set."""
    pem = get_public_key()
    if not pem:
        return None
    try:
        claims = jwt.decode(
            token,
            pem,
            algorithms=["EdDSA"],
            audience=app_slug(),
            issuer="civil",
            leeway=LEEWAY_SECONDS,
            options={"require": ["exp", "iat", "sub"]},
        )
    except jwt.PyJWTError as exc:
        logger.warning("Civil SSO token rejected: %s", exc)
        return None

    if not isinstance(claims["iat"], int) or not isinstance(claims["exp"], int):
        logger.warning("Civil SSO token rejected: non-numeric iat/exp")
        return None
    if claims["exp"] - claims["iat"] > MAX_TOKEN_LIFETIME_SECONDS:
        logger.warning("Civil SSO token rejected: lifetime over %ds", MAX_TOKEN_LIFETIME_SECONDS)
        return None
    if claims["iat"] > time.time() + LEEWAY_SECONDS:
        logger.warning("Civil SSO token rejected: issued in the future")
        return None

    sub = claims["sub"]
    if not isinstance(sub, str) or not sub.strip():
        logger.warning("Civil SSO token rejected: missing subject")
        return None

    if "state" in claims:
        if (
            not isinstance(claims["state"], str)
            or not expected_state
            or not hmac.compare_digest(claims["state"], expected_state)
        ):
            logger.warning("Civil SSO token rejected: state claim mismatch")
            return None
    elif getattr(settings, "CIVIL_REQUIRE_TOKEN_STATE", False):
        logger.warning("Civil SSO token rejected: state claim required but absent")
        return None

    pq_key = CachedCivilKey.current_pq()
    if pq_key:
        if not _pq_verifies(token, pq_sig, pq_key):
            logger.warning("Civil SSO token rejected: post-quantum signature missing or invalid")
            return None
    elif getattr(settings, "CIVIL_REQUIRE_PQ", False):
        logger.warning("Civil SSO token rejected: CIVIL_REQUIRE_PQ is set but no key is stored")
        return None

    if not _consume(token, claims):
        return None
    return claims


def _consume(token: str, claims: dict) -> bool:
    """Record this token as used. False when it was used before."""
    jti = claims.get("jti")
    # Without a jti, key on the signed part (header.payload), not the raw
    # string: the signature segment has more than one spelling PyJWT accepts
    # (e.g. with base64 "==" padding), while the signed part cannot change
    # without breaking the signature.
    signed_part = token.strip().rsplit(".", 1)[0]
    key = f"jti:{jti}" if isinstance(jti, str) and jti else f"signed:{signed_part}"
    digest = hashlib.sha256(key.encode()).hexdigest()
    now = timezone.now()
    UsedCivilToken.objects.filter(expires_at__lt=now).delete()
    expires = datetime.fromtimestamp(claims["exp"] + LEEWAY_SECONDS, tz=UTC)
    try:
        with transaction.atomic():
            UsedCivilToken.objects.create(digest=digest, expires_at=expires)
    except IntegrityError:
        logger.warning("Civil SSO token replayed")
        return False
    return True
