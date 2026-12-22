"""Microsoft 365 OAuth2 for mailbox polling and sending (issue #46.2).

Microsoft disabled basic auth for IMAP, so an M365 inbox authenticates with an
access token instead of a password. Customers register their own Entra app and
put its client id/secret/tenant in the environment; each inbox keeps its own
refresh token (encrypted at rest, issue #12), which is exchanged for a short
lived access token used for XOAUTH2 IMAP and for Graph ``sendMail``.

The first refresh token comes from an admin signing in (``oauth_views``).
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta

from decouple import config
from django.utils import timezone

HTTP_TIMEOUT_SECONDS = 10
# Refresh a little early so a token cannot expire mid-conversation.
REFRESH_SKEW_SECONDS = 60
DEFAULT_EXPIRES_IN = 3600

# The IMAP and Graph permissions belong to different services, and Microsoft
# issues a token for one service at a time: a request naming both gets a token
# for the first only. So each has its own access token, all from one refresh
# token. The .Shared scope is for shared mailboxes.
IMAP = "imap"
GRAPH = "graph"
SCOPES = {
    IMAP: ["https://outlook.office.com/IMAP.AccessAsUser.All"],
    GRAPH: [
        "https://graph.microsoft.com/Mail.Send",
        "https://graph.microsoft.com/Mail.Send.Shared",
    ],
}
# What the sign-in page has to ask for (there, one request may name both).
# The last three say which account it was.
WHO = ["openid", "profile", "email"]
CONSENT_SCOPES = [*SCOPES[IMAP], *SCOPES[GRAPH], "offline_access", *WHO]

AUTHORIZE_ENDPOINT = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize"
TOKEN_ENDPOINT = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"


class OAuthError(Exception):
    """A token request failed, carrying only the provider's ``error`` code.

    The message ends up in ``Inbox.last_poll_status`` and outbox failure text,
    so Microsoft's ``error_description`` and transport exception strings (which
    can quote the request body holding the refresh token) are deliberately
    dropped instead of chained.
    """

    def __init__(self, code: str):
        self.code = code or "unknown_error"
        super().__init__(self.code)


def client_id() -> str:
    return config("OAUTH_MICROSOFT_CLIENT_ID", default="")


def client_secret() -> str:
    return config("OAUTH_MICROSOFT_CLIENT_SECRET", default="")


def tenant() -> str:
    return config("OAUTH_MICROSOFT_TENANT", default="common") or "common"


def redirect_base() -> str:
    """Where people open Jackil, as registered with Microsoft. Never guessed."""
    return config("OAUTH_REDIRECT_BASE", default="").strip().rstrip("/")


def redirect_uri() -> str:
    # Not reverse(): that would put /o/<slug>/ of the current page in front.
    return f"{redirect_base()}/inbox/oauth/callback/"


def token_url() -> str:
    return TOKEN_ENDPOINT.format(tenant=tenant())


def xoauth2_string(user: str, token: str) -> str:
    """The XOAUTH2 SASL initial response (see RFC 7628 / Microsoft's IMAP docs)."""
    return f"user={user}\x01auth=Bearer {token}\x01\x01"


def parse_json_body(response) -> dict:
    """Parse a provider response body, tolerating empty or non-JSON payloads.

    Shared with the Graph call in ``apps.inbox.email_service``: both POST
    helpers need the body for its ``error`` code only, never for a token.
    """
    try:
        payload = json.loads(response.read().decode())
    except (OSError, ValueError, UnicodeDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def post_token(url: str, fields: dict) -> tuple[int, dict]:
    """Form-POST a token request and return ``(status, parsed body)``.

    Single HTTP call site for the provider, so it is also the single patch
    point. Error responses are parsed rather than raised: the caller needs the
    ``error`` code.
    """
    request = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(fields).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return response.status, parse_json_body(response)
    except urllib.error.HTTPError as exc:
        return exc.code, parse_json_body(exc)
    except (OSError, ValueError):
        raise OAuthError("provider_unreachable") from None


def authorize_url(state: str, verifier: str) -> str:
    """Microsoft's sign-in page for a mailbox account (PKCE, RFC 7636)."""
    digest = hashlib.sha256(verifier.encode()).digest()
    query = {
        "client_id": client_id(),
        "response_type": "code",
        "response_mode": "query",
        "redirect_uri": redirect_uri(),
        "scope": " ".join(CONSENT_SCOPES),
        "state": state,
        "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
        "code_challenge_method": "S256",
        # Or it would silently take the admin's own account.
        "prompt": "select_account",
    }
    return f"{AUTHORIZE_ENDPOINT.format(tenant=tenant())}?{urllib.parse.urlencode(query)}"


def finish_sign_in(inbox, code: str, verifier: str) -> str:
    """Swap the code Microsoft sent back for tokens and store them. Returns the
    account that signed in."""
    payload = _request_token(
        [*SCOPES[IMAP], "offline_access", *WHO],
        grant_type="authorization_code",
        code=code,
        code_verifier=verifier,
        redirect_uri=redirect_uri(),
    )
    if not payload.get("refresh_token"):
        raise OAuthError("no_refresh_token")
    fields = {
        **_no_tokens(),
        **_token_fields(IMAP, payload),
        "auth_method": inbox.AUTH_OAUTH_MICROSOFT,
        "oauth_account": _account(payload.get("id_token"), inbox.mailbox),
    }
    _store(inbox, fields)
    return fields["oauth_account"]


def disconnect(inbox) -> None:
    fields = {"auth_method": inbox.AUTH_PASSWORD, "oauth_account": "", **_no_tokens()}
    _store(inbox, fields)


def _no_tokens() -> dict:
    fields = {"oauth_refresh_token": ""}
    for service in SCOPES:
        fields[f"oauth_{service}_token"] = ""
        fields[f"oauth_{service}_expires_at"] = None
    return fields


def _store(inbox, fields) -> None:
    for name, value in fields.items():
        setattr(inbox, name, value)
    inbox.save(update_fields=list(fields))


def _account(id_token, mailbox: str) -> str:
    """The address of the account an ID token is about.

    Its signature is not checked: it came straight from Microsoft over TLS
    (OpenID Connect Core 3.1.3.7). It only decides how mail is sent, never who
    may do what, which these claims are not good for.
    """
    try:
        body = str(id_token).split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        audience = claims["aud"]
        names = [str(claims[key]) for key in ("email", "preferred_username") if claims.get(key)]
    except (IndexError, KeyError, TypeError, ValueError):
        raise OAuthError("invalid_id_token") from None
    if not secrets.compare_digest(str(audience).encode(), client_id().encode()) or not names:
        raise OAuthError("invalid_id_token")
    # The sign-in name can differ from the address of the same mailbox.
    own = [name for name in names if name.casefold() == mailbox.casefold()]
    return (own or names)[0][:254]


def refresh_access_token(inbox, service) -> str:
    """Swap the stored refresh token for a new access token and store both."""
    if not inbox.oauth_refresh_token:
        raise OAuthError("not_connected")
    payload = _request_token(
        [*SCOPES[service], "offline_access"],
        grant_type="refresh_token",
        refresh_token=inbox.oauth_refresh_token,
    )
    fields = _token_fields(service, payload)
    # Not saved if the inbox was disconnected while we were asking.
    type(inbox).objects.filter(pk=inbox.pk, auth_method=inbox.AUTH_OAUTH_MICROSOFT).update(**fields)
    for name, value in fields.items():
        setattr(inbox, name, value)
    return fields[f"oauth_{service}_token"]


def _request_token(scopes, **grant) -> dict:
    """Ask for a token; OAuthError unless there is one."""
    if not client_id() or not client_secret():
        # Without the customer's app registration no M365 call can work.
        raise OAuthError("not_configured")
    status, payload = post_token(
        token_url(),
        {
            "client_id": client_id(),
            "client_secret": client_secret(),
            "scope": " ".join(scopes),
            **grant,
        },
    )
    if status >= 400 or not payload.get("access_token"):
        raise OAuthError(str(payload.get("error") or "invalid_response"))
    return payload


def _token_fields(service, payload) -> dict:
    """The inbox fields a token answer fills in."""
    try:
        expires_in = int(payload.get("expires_in") or DEFAULT_EXPIRES_IN)
    except (TypeError, ValueError):
        expires_in = DEFAULT_EXPIRES_IN
    fields = {
        f"oauth_{service}_token": str(payload["access_token"]),
        f"oauth_{service}_expires_at": timezone.now() + timedelta(seconds=expires_in),
    }
    if payload.get("refresh_token"):
        # Microsoft may rotate it; keep the newest.
        fields["oauth_refresh_token"] = str(payload["refresh_token"])
    return fields


def _cached(inbox, service):
    token = getattr(inbox, f"oauth_{service}_token")
    expires_at = getattr(inbox, f"oauth_{service}_expires_at")
    if token and expires_at:
        if (expires_at - timezone.now()).total_seconds() > REFRESH_SKEW_SECONDS:
            return token
    return ""


def access_token(inbox, service) -> str:
    """The inbox's access token for IMAP or GRAPH, refreshed when needed."""
    token = _cached(inbox, service)
    if token:
        return token
    # This copy may be old: every row of an outbox batch carries its own, and
    # the poller runs next to the sender.
    inbox.refresh_from_db(
        fields=["oauth_refresh_token", f"oauth_{service}_token", f"oauth_{service}_expires_at"]
    )
    return _cached(inbox, service) or refresh_access_token(inbox, service)
