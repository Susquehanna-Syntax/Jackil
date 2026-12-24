"""Connecting QuickBooks or Xero, and what was sent there."""

import re
import secrets
import time

from django.conf import settings
from django.contrib import messages
from django.db import transaction
from django.http import Http404, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from apps.inbox.oauth import redirect_base
from apps.tenancy.addresses import path_in
from apps.tenancy.models import Organization

from .access import companies, owner_page
from .accounting import PROVIDERS, client_for, queue
from .accounting.client import Later, Refused, SignInLost, redirect_uri
from .forms import AccountingForm
from .models import AccountingConnection, SyncedRow

SESSION_KEY = "accounting_connect"
SIGN_IN_SECONDS = 15 * 60
SHOWN = 200


@owner_page
def accounting(request):
    connection = AccountingConnection.current()
    if connection is None:
        services = [
            {
                "provider": client.provider,
                "name": client.name,
                "ready": all(client.credentials()),
                "prefix": client.provider.upper(),
            }
            for client in PROVIDERS.values()
        ]
        context = {"services": services, "callback": redirect_uri() if redirect_base() else ""}
        return render(request, "crm/accounting_new.html", context)
    form, problem = None, connection.problem
    if not problem:
        try:
            choices = client_for(connection).choices()
        except (Refused, Later) as exc:
            problem = str(exc)
        except SignInLost:
            problem = f"{connection.get_provider_display()} does not accept the sign-in any more."
        else:
            form = AccountingForm(request.POST or None, connection=connection, choices=choices)
            if form.is_valid():
                with transaction.atomic():
                    form.save()
                    queue.catch_up(connection)
                messages.success(request, "Saved. What is not there yet goes within a few minutes.")
                return redirect("crm:accounting")
    rows = connection.rows
    context = {
        "books": connection,
        "form": form,
        "problem": problem,
        "waiting": rows.filter(state=SyncedRow.WAITING).count(),
        "failed": rows.filter(state=SyncedRow.FAILED).count(),
        "sandbox": connection.provider == "qbo" and PROVIDERS["qbo"].sandbox(),
    }
    return render(request, "crm/accounting.html", context)


@owner_page
@require_POST
@never_cache
def connect(request):
    """Start a sign-in and show the link to the service. A page with a link, not a
    redirect: ``form-action 'self'`` holds for where a form post ends up as well."""
    client = PROVIDERS.get(request.POST.get("provider", ""))
    if client is None:
        raise Http404
    problem = _not_ready(request, client)
    if problem:
        messages.error(request, problem)
        return redirect("crm:accounting")
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    request.session[SESSION_KEY] = {
        "state": state,
        "verifier": verifier,
        "provider": client.provider,
        "at": int(time.time()),
    }
    context = {"service": client.name, "url": client.sign_in_url(state, verifier)}
    return render(request, "crm/accounting_connect.html", context)


def _not_ready(request, client):
    """Why a sign-in could not finish from here, or ''."""
    if not all(client.credentials()):
        prefix = client.provider.upper()
        return f"Set {prefix}_CLIENT_ID and {prefix}_CLIENT_SECRET first."
    base = redirect_base()
    if not base:
        return "Set OAUTH_REDIRECT_BASE to this site's https:// address first."
    # The browser is sent there, and the sign-in is in a cookie of that host only.
    if base.partition("://")[2].casefold() != request.get_host().casefold():
        return f"Open Jackil at {base} to connect it."
    return ""


@owner_page
@require_GET
@never_cache
def callback(request):
    """Where the service sends the browser back to, with a code or an error."""
    pending = request.session.pop(SESSION_KEY, None)
    state = request.GET.get("state", "")
    if (
        not pending
        or time.time() - pending["at"] > SIGN_IN_SECONDS
        or not secrets.compare_digest(state.encode(), pending["state"].encode())
    ):
        return HttpResponseBadRequest(
            "This sign-in has expired or was already used. Go back and connect again.",
            content_type="text/plain",
        )
    client = PROVIDERS[pending["provider"]]
    try:
        if "code" not in request.GET:
            # From the address bar, so anything could be in it.
            code = request.GET.get("error", "")
            raise Refused(code if re.fullmatch(r"\w{1,60}", code) else "It sent no code back.")
        books = _sign_in(client, request, pending["verifier"])
    except (Refused, Later) as exc:
        messages.error(request, f"{client.name} was not connected: {exc}")
    except SignInLost:
        messages.error(request, f"{client.name} was not connected: it refused the sign-in.")
    else:
        messages.success(request, f"Connected to {books.name} in {client.name}.")
    return redirect(path_in(request, Organization.default(), "crm:accounting"))


def _sign_in(client, request, verifier):
    fresh = AccountingConnection(provider=client.provider, connected_by=request.user)
    if client.provider == "qbo":
        # It goes into the path of every call. That the tokens are for this very
        # company shows in introduce(): Intuit refuses them for any other.
        fresh.remote_id = request.GET.get("realmId", "")
        if not re.fullmatch(r"[0-9]{1,30}", fresh.remote_id):
            raise Refused("It did not say which company was picked.")
    service = client(fresh)
    service.sign_in(request.GET["code"], verifier)
    try:
        currency = service.introduce()
        if currency != settings.CRM_CURRENCY:
            raise Refused(
                f"Its books are in {currency}, and the CRM is in {settings.CRM_CURRENCY}."
            )
    except (KeyError, IndexError, TypeError):
        service.sign_out()
        raise Refused("It gave an answer that could not be read.") from None
    except (Refused, Later, SignInLost):
        service.sign_out()
        raise
    return _activate(fresh)


@transaction.atomic
def _activate(fresh):
    AccountingConnection.objects.filter(active=True).update(
        active=False, access_token="", refresh_token=""
    )
    fields = ("name", "country", "access_token", "refresh_token", "expires_at", "connected_by")
    known, _ = AccountingConnection.objects.update_or_create(
        provider=fresh.provider,
        remote_id=fresh.remote_id,
        defaults={name: getattr(fresh, name) for name in fields}
        | {"active": True, "problem": "", "connected_at": timezone.now()},
    )
    if known.since:
        queue.catch_up(known)
    return known


@owner_page
@require_POST
def disconnect(request):
    connection = AccountingConnection.current()
    if connection:
        # Ours first: from then on nothing is sent, whatever the service answers.
        rows = AccountingConnection.objects.filter(pk=connection.pk)
        rows.update(active=False, access_token="", refresh_token="", problem="")
        client_for(connection).sign_out()
        messages.success(request, f"{connection.name} is disconnected. What was sent stays there.")
    return redirect("crm:accounting")


def _theirs(request):
    """The rows of the companies this person works for, as everywhere in the CRM."""
    connection = AccountingConnection.current()
    if connection is None:
        return SyncedRow.objects.none()
    return connection.rows.filter(organization__in=companies(request))


@owner_page
def log(request):
    connection, rows = AccountingConnection.current(), _theirs(request)
    if connection is None:
        return redirect("crm:accounting")
    state = request.GET.get("state", "")
    if state in dict(SyncedRow.STATES):
        rows = rows.filter(state=state)
    context = {
        "books": connection,
        "rows": rows.select_related("organization")[:SHOWN],
        "states": SyncedRow.STATES,
        "state": state,
        "others": connection.rows.exclude(organization__in=companies(request))
        .filter(state=SyncedRow.FAILED)
        .count(),
        "failed": connection.rows.filter(state=SyncedRow.FAILED).exists(),
    }
    return render(request, "crm/accounting_log.html", context)


@owner_page
@require_POST
def again(request):
    """Every row that failed, of all companies: it shows none of them."""
    connection = AccountingConnection.current()
    if connection:
        failed = connection.rows.filter(state=SyncedRow.FAILED)
        queue.again(failed.values_list("pk", flat=True))
        messages.success(request, "They go again within a few minutes.")
    return redirect("crm:accounting_log")


@owner_page
@require_POST
def settle(request, pk):
    """Try one row again, or say that somebody did it by hand."""
    row = get_object_or_404(_theirs(request), pk=pk)
    if "by_hand" in request.POST:
        rows = SyncedRow.objects.filter(pk=row.pk, state=SyncedRow.FAILED)
        rows.update(state=SyncedRow.DONE, note=f"Done by hand, says {request.user.username}.")
    else:
        queue.again([row.pk])
        messages.success(request, "It goes again within a few minutes.")
    return redirect("crm:accounting_log")


def in_books(invoice):
    """How *invoice* is doing in the books, or None."""
    connection = AccountingConnection.current()
    if connection is None:
        return None
    rows = connection.rows.filter(kind=SyncedRow.INVOICE, object_id=invoice.pk)
    return rows.select_related("connection").first()
