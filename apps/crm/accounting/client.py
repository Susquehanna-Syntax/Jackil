"""What both services have in common: signing in with OAuth 2, and calling them."""

import base64
import hashlib
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta
from decimal import Decimal

from decouple import config
from django.db import transaction
from django.utils import timezone

from apps.api.outbound import AddressRefused, open_url
from apps.inbox.oauth import redirect_base

logger = logging.getLogger("jackil.crm")

TIMEOUT = 20
#: An access token is replaced this long before it ends.
EARLY = timedelta(seconds=90)
#: Answers that mean "try again later" and not "no".
BUSY = (408, 425, 429)


class Refused(Exception):
    """The service said no, and would again. The text is fit to show an admin."""


class NotFound(Refused):
    pass


class Later(Exception):
    """No answer, or the service is busy. We do not know whether it was done."""


class SignInLost(Exception):
    """The connection does not work any more: somebody has to sign in again."""


def redirect_uri():
    # Not reverse(): that would put /o/<slug>/ of the current page in front.
    return f"{redirect_base()}/crm/settings/accounting/callback/"


def percent_key(percent):
    """8.250 and 8.25 are one rate: both are "8.25"."""
    return f"{Decimal(percent).normalize():f}"


def as_sent(line):
    """``(description, quantity, price)`` of an invoice line. Both services want
    quantity times price to be the amount to the cent, so a line where discount or
    rounding gets in between is sent as one piece, with the sum in its text."""
    if line.quantity * line.unit_price == line.net:
        return line.description, line.quantity, line.unit_price
    sum_ = f"{percent_key(line.quantity)} × {line.unit_price}"
    if line.discount:
        sum_ += f", {percent_key(line.discount)}% off"
    return f"{line.description} ({sum_})", Decimal(1), line.net


def marker(payment):
    """Written on every payment we send, to know it again."""
    return f"Jackil {payment.invoice.number} #{payment.pk}"


class Client:
    provider = name = authorize = token = revoke = scope = ""
    uses_pkce = False

    def __init__(self, connection):
        self.connection = connection

    # ---- signing in

    @classmethod
    def credentials(cls):
        prefix = cls.provider.upper()
        return config(f"{prefix}_CLIENT_ID", default=""), config(
            f"{prefix}_CLIENT_SECRET", default=""
        )

    @classmethod
    def sign_in_url(cls, state, verifier):
        query = {
            "client_id": cls.credentials()[0],
            "response_type": "code",
            "redirect_uri": redirect_uri(),
            "scope": cls.scope,
            "state": state,
        }
        if cls.uses_pkce:
            digest = hashlib.sha256(verifier.encode()).digest()
            query["code_challenge"] = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            query["code_challenge_method"] = "S256"
        return f"{cls.authorize}?{urllib.parse.urlencode(query)}"

    def sign_in(self, code, verifier):
        """Swap the code the browser brought back for tokens, on the connection."""
        fields = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri()}
        if self.uses_pkce:
            fields["code_verifier"] = verifier
        self._take(self._token_call(self.token, fields))

    def _take(self, payload):
        access, refresh = payload.get("access_token"), payload.get("refresh_token")
        seconds = payload.get("expires_in")
        if not (isinstance(access, str) and access and isinstance(refresh, str) and refresh):
            raise SignInLost
        row = self.connection
        row.access_token, row.refresh_token = access, refresh
        seconds = seconds if isinstance(seconds, int) and 0 < seconds < 86400 else 1800
        row.expires_at = timezone.now() + timedelta(seconds=seconds)

    def _token_call(self, url, fields):
        """The tokens are in no message and no log, and neither is what came back."""
        basic = base64.b64encode(":".join(self.credentials()).encode()).decode()
        request = urllib.request.Request(
            url,
            data=urllib.parse.urlencode(fields).encode(),
            headers={"Authorization": f"Basic {basic}", "Accept": "application/json"},
        )
        try:
            with open_url(request, TIMEOUT, allow_private=True) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            if exc.code >= 500 or exc.code in BUSY:
                raise Later(f"{self.name} is busy ({exc.code}).") from None
            logger.warning("%s refused a token request: %s", self.name, exc.code)
            raise SignInLost from None
        except (OSError, AddressRefused):
            raise Later(f"{self.name} could not be reached.") from None
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            payload = {}
        return payload if isinstance(payload, dict) else {}

    def _refresh(self, seen):
        """A new access token in place of *seen*. A refresh token works once, so two
        processes must not use it at the same time, and the new one is saved at once."""
        if not self.connection.pk:
            raise SignInLost
        with transaction.atomic():
            row = type(self.connection).objects.select_for_update().get(pk=self.connection.pk)
            self.connection = row
            if not row.refresh_token:
                raise SignInLost
            if row.access_token != seen:
                return
            fields = {"grant_type": "refresh_token", "refresh_token": row.refresh_token}
            self._take(self._token_call(self.token, fields))
            row.save(update_fields=["access_token", "refresh_token", "expires_at"])

    def sign_out(self):
        """Tell the service to forget the tokens. Ours are deleted whatever it says."""
        try:
            self._token_call(self.revoke, {"token": self.connection.refresh_token})
        except (Later, SignInLost):
            logger.warning("%s did not take the tokens back", self.name)

    # ---- calls

    def headers(self):
        return {}

    def call(self, method, url, *, query=None, body=None, key=None):
        """The JSON object that *url* answers with. A list comes as its "rows"."""
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        if self.connection.expires_at - EARLY <= timezone.now():
            self._refresh(self.connection.access_token)
        used = self.connection.access_token
        try:
            return self._send(method, url, body, key)
        except SignInLost:
            self._refresh(used)
        return self._send(method, url, body, key)

    def _send(self, method, url, body, key):
        headers = {
            "Authorization": f"Bearer {self.connection.access_token}",
            "Accept": "application/json",
            **self.headers(),
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key:
            headers["Idempotency-Key"] = key
        data = None if body is None else json.dumps(body, default=_plain).encode()
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with open_url(request, TIMEOUT, allow_private=True) as response:
                answer = json.load(response)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise SignInLost from None
            if exc.code >= 500 or exc.code in BUSY:
                raise Later(f"{self.name} is busy ({exc.code}).") from None
            raise self._refusal(exc) from None
        except (OSError, AddressRefused):
            raise Later(f"{self.name} could not be reached.") from None
        except ValueError:
            raise Later(f"{self.name} gave an answer that could not be read.") from None
        if isinstance(answer, list):
            answer = {"rows": answer}
        if not isinstance(answer, dict):
            raise Later(f"{self.name} gave an answer that could not be read.")
        return answer

    def _refusal(self, exc):
        try:
            answer = json.load(exc)
            reason, missing = self.reason(answer)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
            reason, missing = "", False
        kind = NotFound if missing or exc.code == 404 else Refused
        return kind(f"{self.name} refused it: {str(reason or exc.code)[:300]}")

    def reason(self, answer):
        """``(what is wrong, whether the thing is not there)`` of an error answer."""
        raise NotImplementedError

    # ---- what was chosen on the settings page

    def chosen(self, name):
        return self.connection.maps.get(name) or ""

    def item_for(self, line):
        """The product or account a line is booked on."""
        sold = line.quote_line.catalog_item_id if line.quote_line_id else None
        return (self.chosen("items") or {}).get(str(sold)) or self.chosen("item")

    def tax_for(self, percent):
        code = (self.chosen("tax") or {}).get(percent_key(percent))
        if not code:
            raise Refused(
                f"No tax code is chosen for {percent_key(percent)}%. Choose one in the settings."
            )
        return code


def _plain(value):
    if isinstance(value, Decimal):
        # Two or three decimals, far from where a float would round them.
        return float(value)
    return value.isoformat()
