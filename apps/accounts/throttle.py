"""Brute-force throttling for both steps of a sign-in (issue #19).

Every failed guess — wrong password, wrong authenticator code, wrong recovery
code — writes a row in ``LoginAttempt``, and each step asks this module before
it tries again. Rows rather than cache keys because the default cache is a
per-process LocMem and gunicorn runs three workers: a counter there is five
guesses per worker, not five per account.

Deployment note: the per-address limit reads ``REMOTE_ADDR``. Behind a proxy
every request arrives from the proxy, and one shared counter would let anyone
lock everybody out with twenty wrong passwords. So behind a proxy
(``TRUST_X_FORWARDED_PROTO``) there is no per-address limit, only the
per-account one, unless ``TRUST_X_FORWARDED_FOR`` says the proxy appends the
client's address to ``X-Forwarded-For``. Then the last entry, the one the
proxy itself wrote, is the address; earlier entries come from the client and
are never read.
"""

from datetime import timedelta
from ipaddress import ip_address

from django.conf import settings
from django.utils import timezone

from .models import LoginAttempt

#: How long one guess keeps counting.
WINDOW = timedelta(minutes=15)
#: Guesses for a single account inside the window before it is locked.
MAX_FAILURES_PER_USERNAME = 5
#: Well above the per-account figure, so an office sharing one address still
#: gets five tries per account rather than five between them all.
MAX_FAILURES_PER_IP = 20
#: How long rows are kept before the next write prunes them.
KEEP_FOR = timedelta(hours=24)
#: The name column's own width, so the shape written and the shape looked up
#: cannot drift apart from the shape stored.
NAME_LENGTH = LoginAttempt._meta.get_field("username").max_length


def _name_key(username):
    """The username in the shape ``LoginAttempt`` holds it: trimmed, and no
    longer than the column. Every caller goes through here, because a counter
    that wrote ``aria`` and looked up ``aria  `` would never meet itself."""
    return str(username or "").strip()[:NAME_LENGTH]


def client_ip(request):
    """The address that connected, or ``None`` when the request carries none.

    ``None`` (rather than a blank) is deliberate: rows with no address are not
    counted together, so an install that strips ``REMOTE_ADDR`` loses the
    per-address limit and keeps the per-account one, instead of every anonymous
    guess pooling into one shared bucket.

    Text that is not an address counts as no address either. A server that
    cannot name the peer sometimes writes a word in ``REMOTE_ADDR``, and a word
    written into an address column is a write the database refuses — which
    fails the whole sign-in, not just the guess. What is kept is written in one
    canonical form, so all of one peer's guesses land in one bucket.
    """
    if getattr(settings, "TRUST_X_FORWARDED_FOR", False):
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR") or ""
        presented = forwarded.split(",")[-1]
    elif getattr(settings, "BEHIND_A_PROXY", False):
        return None  # the proxy's address would pool every visitor together
    else:
        presented = request.META.get("REMOTE_ADDR") or ""
    presented = presented.strip().split("%", 1)[0]
    try:
        return str(ip_address(presented))
    except ValueError:
        return None


def _in_window():
    return LoginAttempt.objects.filter(created_at__gte=timezone.now() - WINDOW)


def is_blocked(username, ip) -> bool:
    """Whether this account or this address has spent its guesses.

    Accounts are matched case-insensitively: sign-in treats ``Aria`` and
    ``aria`` as the same person, so the counter has to as well.
    """
    name = _name_key(username)
    if name:
        names = _in_window().filter(username__iexact=name).count()
        if names >= MAX_FAILURES_PER_USERNAME:
            return True
    if not ip:
        return False
    return _in_window().filter(ip=ip).count() >= MAX_FAILURES_PER_IP


def begin_attempt(username, ip):
    """Count this guess before it is tried; returns ``(blocked, attempt)``.

    The row goes in first and the count includes it, so guesses sent at the
    same moment cannot all slip under the limit together. A refused guess takes
    its row back out, so a lock still expires. Otherwise the caller keeps the
    row for a wrong answer, or clears the account's rows for a right one.
    """
    attempt = LoginAttempt.objects.create(username=_name_key(username), ip=ip or None)
    name = attempt.username
    window = _in_window().filter(pk__lte=attempt.pk)
    over = bool(name) and window.filter(username__iexact=name).count() > MAX_FAILURES_PER_USERNAME
    if not over and ip:
        over = window.filter(ip=ip).count() > MAX_FAILURES_PER_IP
    if over:
        attempt.delete()
        return True, None
    LoginAttempt.objects.filter(created_at__lt=timezone.now() - KEEP_FOR).delete()
    return False, attempt


def record_failure(username, ip) -> None:
    """Count one failed guess, then drop rows nobody counts any more.

    Pruning rides along with the write rather than waiting on a cron job: for a
    table this size the cleanup only has to happen, not to happen on the hour.
    """
    LoginAttempt.objects.create(username=_name_key(username), ip=ip or None)
    LoginAttempt.objects.filter(created_at__lt=timezone.now() - KEEP_FOR).delete()


def clear_username_failures(username) -> None:
    """Forget one account's guesses when its password matched.

    The address rows stay: dropping them would let a single correct password
    erase the record of everyone else guessing from the same address.
    """
    name = _name_key(username)
    if name:
        LoginAttempt.objects.filter(username__iexact=name).delete()
