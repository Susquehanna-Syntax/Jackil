"""Asking the other help desk, patiently."""

import json
import time
import urllib.error
import urllib.request
from datetime import datetime
from urllib.parse import urlencode, urlsplit

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.api.outbound import AddressRefused, open_url

from . import Gone, HelpdeskError

TIMEOUT = 60
ATTEMPTS = 5
#: Freshdesk counts by the minute on most plans and by the hour on some.
LONGEST_WAIT = 3600
MAX_ANSWER = 64 * 1024 * 1024


class Site:
    """The help desk at *url*, which only ever gets its key in *headers*."""

    def __init__(self, url, headers, *, allow_http=False):
        parts = urlsplit(url.strip())
        if parts.scheme not in ("https", "http") or not parts.hostname or parts.query:
            raise HelpdeskError("Give the whole address, like https://help.example.com.")
        if parts.username or parts.password:
            raise HelpdeskError("Leave the name and password out of the address.")
        if parts.scheme == "http" and not allow_http:
            raise HelpdeskError(
                "Over http anybody on the way can read the key. Use https, or --allow-http "
                "on a network you trust."
            )
        self.host = parts.netloc.lower()
        self.url = url.strip().rstrip("/")
        self.headers = headers

    def get(self, path, **query):
        """The JSON at *path*."""
        url = f"{self.url}/{path}" + (f"?{urlencode(query)}" if query else "")
        raw = self._read(url, self.headers, MAX_ANSWER, allow_private=True)
        try:
            return json.loads(raw)
        except ValueError:
            raise HelpdeskError(f"{path}: the answer is not JSON.") from None

    def file(self, path, limit):
        return self._read(f"{self.url}/{path}", self.headers, limit, allow_private=True)

    def file_elsewhere(self, url, limit):
        """A file at an address the help desk gave: without the key, and never
        on this server's own network."""
        if urlsplit(url).scheme != "https":
            raise Gone("its address is not https")
        return self._read(url, {}, limit, allow_private=False)

    def _read(self, url, headers, limit, allow_private):
        request = urllib.request.Request(url, headers=headers)
        path = urlsplit(url).path
        for attempt in range(1, ATTEMPTS + 1):
            try:
                with open_url(request, TIMEOUT, allow_private=allow_private) as response:
                    content = response.read(limit + 1)
                if len(content) > limit:
                    raise Gone(f"{path} is too large")
                return content
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 404, 410):
                    raise Gone(f"{path} answered {exc.code}") from None
                if exc.code not in (429, 500, 502, 503, 504) or attempt == ATTEMPTS:
                    raise HelpdeskError(f"{path} answered {exc.code}") from None
                wait = exc.headers.get("Retry-After") or ""
                time.sleep(min(int(wait), LONGEST_WAIT) if wait.isdecimal() else 2**attempt)
            except AddressRefused as exc:
                raise Gone(f"{path}: {exc}") from None
            except (OSError, ValueError) as exc:
                if attempt == ATTEMPTS:
                    raise HelpdeskError(f"{path}: {type(exc).__name__}") from None
                time.sleep(2**attempt)


def when(text) -> datetime | None:
    """A time as APIs write it."""
    found = parse_datetime(text) if isinstance(text, str) else None
    if found is not None and timezone.is_naive(found):
        found = timezone.make_aware(found, timezone.get_fixed_timezone(0))
    return found


def size_of(value) -> int:
    """A size that may come as text."""
    text = str(value or 0)
    return int(text) if text.isdecimal() else 0
