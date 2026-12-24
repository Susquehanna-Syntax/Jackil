"""Microsoft 365 OAuth2 for mailbox polling and sending (issue #46.2).

Microsoft disabled basic auth for IMAP, so an M365 inbox authenticates with an
access token instead of a password. Customers register their own Entra app and
put its client id/secret/tenant in the environment; each inbox keeps its own
refresh token (encrypted at rest, issue #12), which is exchanged for a short
lived access token used for XOAUTH2 IMAP and for Graph ``sendMail``.

The consent link that produces the first refresh token is phase 46.3.
"""

from __future__ import annotations

import json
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
CONSENT_SCOPES = [*SCOPES[IMAP], *SCOPES[GRAPH], "offline_access"]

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


def refresh_access_token(inbox, service) -> str:
    """Swap the stored refresh token for a new access token and store both."""
    if not client_id() or not client_secret():
        # Without the customer's app registration no M365 call can work.
        raise OAuthError("not_configured")
    if not inbox.oauth_refresh_token:
        raise OAuthError("not_connected")
    status, payload = post_token(
        token_url(),
        {
            "client_id": client_id(),
            "client_secret": client_secret(),
            "grant_type": "refresh_token",
            "refresh_token": inbox.oauth_refresh_token,
            "scope": " ".join([*SCOPES[service], "offline_access"]),
        },
    )
    token = payload.get("access_token")
    if status >= 400 or not token:
        raise OAuthError(str(payload.get("error") or "invalid_response"))
    try:
        expires_in = int(payload.get("expires_in") or DEFAULT_EXPIRES_IN)
    except (TypeError, ValueError):
        expires_in = DEFAULT_EXPIRES_IN
    fields = {
        f"oauth_{service}_token": str(token),
        f"oauth_{service}_expires_at": timezone.now() + timedelta(seconds=expires_in),
    }
    if payload.get("refresh_token"):
        # Microsoft may rotate it; keep the newest.
        fields["oauth_refresh_token"] = str(payload["refresh_token"])
    # Not saved if the inbox was disconnected while we were asking.
    type(inbox).objects.filter(pk=inbox.pk, auth_method=inbox.AUTH_OAUTH_MICROSOFT).update(**fields)
    for name, value in fields.items():
        setattr(inbox, name, value)
    return str(token)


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
