"""Connecting an inbox to Microsoft 365 (issue #46): the sign-in round trip."""

import re
import secrets
import time

from django.contrib import messages
from django.http import HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from apps.console.decorators import admin_required
from apps.tenancy.addresses import path_in

from . import oauth
from .models import Inbox

SESSION_KEY = "oauth_connect"
SIGN_IN_SECONDS = 15 * 60


@admin_required
@require_POST
@never_cache
def connect(request, pk):
    """Start a sign-in and show the link to Microsoft.

    A page with a link, not a redirect: browsers apply ``form-action 'self'``
    to where a form post ends up, so a redirect to Microsoft would be blocked.
    """
    inbox = get_object_or_404(Inbox.objects.for_org(request.organization), pk=pk)
    problem = _not_ready(request)
    if problem:
        messages.error(request, problem)
        return redirect("console:inbox_edit", inbox.pk)
    state, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(64)
    request.session[SESSION_KEY] = {
        "state": state,
        "verifier": verifier,
        "inbox": inbox.pk,
        "at": int(time.time()),
    }
    context = {
        "inbox": inbox,
        "microsoft_url": oauth.authorize_url(state, verifier),
        "section": "email",
    }
    return render(request, "console/inbox_connect.html", context)


def _not_ready(request):
    """Why a sign-in could not finish from here, or ''."""
    if not oauth.client_id() or not oauth.client_secret():
        return "Set OAUTH_MICROSOFT_CLIENT_ID and OAUTH_MICROSOFT_CLIENT_SECRET first."
    base = oauth.redirect_base()
    if not base:
        return "Set OAUTH_REDIRECT_BASE to this site's https:// address first."
    # Microsoft sends the browser there, and the sign-in is kept in a cookie
    # that only this host gets back.
    if base.partition("://")[2].casefold() != request.get_host().casefold():
        return f"Open Jackil at {base} to connect a mailbox."
    return ""


@admin_required
@require_GET
@never_cache
def callback(request):
    """Where Microsoft sends the browser back to, with a code or an error."""
    pending = request.session.pop(SESSION_KEY, None)
    state = request.GET.get("state", "")
    if (
        not pending
        or time.time() - pending["at"] > SIGN_IN_SECONDS
        or not secrets.compare_digest(state.encode(), pending["state"].encode())
    ):
        return HttpResponseBadRequest(
            "This sign-in has expired or was already used. Go back to the inbox and connect again.",
            content_type="text/plain",
        )
    # Of any organization this admin is in: Microsoft knows one address of ours,
    # so the organization the sign-in started in is not in the path.
    inbox = get_object_or_404(Inbox.objects.for_user(request.user), pk=pending["inbox"])
    try:
        if "code" not in request.GET:
            raise oauth.OAuthError(request.GET.get("error", ""))
        account = oauth.finish_sign_in(inbox, request.GET["code"], pending["verifier"])
    except oauth.OAuthError as exc:
        # From the address bar, so anything could be in it.
        code = exc.code if re.fullmatch(r"\w{1,60}", exc.code) else "unknown_error"
        messages.error(request, f"Microsoft 365 was not connected: {code}.")
    else:
        messages.success(request, f"“{inbox.name}” is connected to Microsoft 365 as {account}.")
    return redirect(path_in(request, inbox.organization, "console:inbox_edit", pk=inbox.pk))


@admin_required
@require_POST
def disconnect(request, pk):
    inbox = get_object_or_404(Inbox.objects.for_org(request.organization), pk=pk)
    oauth.disconnect(inbox)
    messages.success(request, f"“{inbox.name}” is no longer connected to Microsoft 365.")
    return redirect("console:inbox_edit", inbox.pk)
