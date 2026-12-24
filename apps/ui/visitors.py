"""Pages that somebody without an account can open: a quote, a public help center."""

from django.core.cache import cache
from django.http import HttpResponse

from apps.accounts.throttle import client_ip

#: Requests in one minute from one address, or for one thing somebody was sent.
PER_MINUTE = 60


def too_many(key, limit=None) -> bool:
    """Count one request for *key*; whether that is more than *limit* in a minute."""
    key = f"visitors:{key}"
    cache.add(key, 0, 60)
    try:
        return cache.incr(key) > (limit or PER_MINUTE)
    except ValueError:  # it ran out between the two
        return False


def refusal():
    answer = HttpResponse("Too many requests. Try again in a minute.", status=429)
    answer["Retry-After"] = "60"
    return answer


def answer_visitor(request, view, limit=None):
    """What *view* answers, unless this address asks too often. Nothing of it is
    kept by a browser, a proxy or a search engine, and no other site is told the
    address, since the address is the key."""
    ip = client_ip(request)
    answer = refusal() if ip and too_many(ip, limit) else view()
    answer["Cache-Control"] = "no-store, private"
    answer["X-Robots-Tag"] = "noindex, nofollow"
    answer["Referrer-Policy"] = "same-origin"
    return answer
