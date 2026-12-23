"""The SAML flow: start → identity provider → assertion consumer service.

Failure philosophy, copied from Civil SSO: every failure lands on the
ordinary login page (``?saml=failed``). A down or misconfigured IdP must
never produce an error page or lock out local sign-in.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.core.signing import BadSignature
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from onelogin.saml2.auth import OneLogin_Saml2_Auth
from onelogin.saml2.settings import OneLogin_Saml2_Settings

from apps.console.decorators import admin_required
from apps.licensing.gates import business_page
from apps.mfa import conf as mfa_conf
from apps.mfa.views import begin as mfa_begin
from apps.saml import service
from apps.saml.forms import SamlConfigForm
from apps.saml.models import SamlConfig, SamlIdentity, SamlUsedRequest

logger = logging.getLogger("saml")

_NEXT_SESSION_KEY = "saml_next"
_REQUEST_SESSION_KEY = "saml_request_id"
_BACKEND = "django.contrib.auth.backends.ModelBackend"
REQUEST_COOKIE = "saml_req"
# Django's cookie signer extends this with the cookie name, so the value only
# has to be stable across the round trip. The id is visible to the browser
# either way; signing keeps it from being forged.
_REQUEST_SALT = "jackil.saml.request"
_REQUEST_TTL = 600


def prepare_request(request):
    return {
        "https": "on" if request.is_secure() else "off",
        "http_host": request.get_host(),
        "script_name": request.path,
        "get_data": request.GET.copy(),
        "post_data": request.POST.copy(),
    }


def login_start(request):
    """Kick off SSO: remember a safe ``next``, bounce to the IdP."""
    if not service.active():
        raise Http404

    nxt = request.GET.get("next", "")
    if not (nxt and url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()})):
        nxt = ""
    if nxt:
        request.session[_NEXT_SESSION_KEY] = nxt
    auth = OneLogin_Saml2_Auth(prepare_request(request), service.settings_dict(request))
    target = auth.login(return_to=nxt or None)
    # Remembered so the answer can be matched to this request: an assertion
    # nobody here asked for (unsolicited, or replayed) is refused. The session
    # copy serves a same-site IdP; the cookie rides an IdP's cross-site POST,
    # which the session cookie's SameSite=Lax keeps at home.
    request_id = auth.get_last_request_id()
    request.session[_REQUEST_SESSION_KEY] = request_id
    response = redirect(target)
    _offer_request_id(response, request_id)
    return response


def _offer_request_id(response, request_id):
    """Signed so the browser can't pick the id, short-lived because a stalled
    sign-in is one to abandon, SameSite=None to ride the POST back."""
    response.set_signed_cookie(
        REQUEST_COOKIE,
        request_id,
        salt=_REQUEST_SALT,
        max_age=_REQUEST_TTL,
        httponly=True,
        secure=True,
        samesite="None",
    )


def _pending_request_id(request):
    """What this browser was sent to the IdP with, or None when it can't say: no
    cookie, one this server didn't sign, or one past its max_age."""
    try:
        return request.get_signed_cookie(REQUEST_COOKIE, salt=_REQUEST_SALT)
    except (KeyError, BadSignature):
        return None


@csrf_exempt
@require_POST
def acs(request):
    """The assertion consumer service: verify, map or provision, log in."""
    if not service.active():
        raise Http404
    return _expired(_consume(request))


def _consume(request):

    def fail(reason: str):
        logger.warning("SAML sign-in failed: %s", reason)
        return redirect("/login/?saml=failed")

    cfg = SamlConfig.get_solo()
    request_id = request.session.pop(_REQUEST_SESSION_KEY, None) or _pending_request_id(request)
    if not request_id:
        return fail("no sign-in was started from this browser (unsolicited or replayed response)")
    # A request id answers one sign-in. The cookie is only cleared if the browser
    # honours that, so the server keeps its own record of ids already used.
    if not _use_up(request_id):
        return fail("this sign-in request was already answered (replayed response)")
    auth = OneLogin_Saml2_Auth(prepare_request(request), service.settings_dict(request))
    try:
        auth.process_response(request_id=request_id)
    except Exception as malformed:  # junk in from the IdP is a failed sign-in, not a 500
        return fail(f"malformed assertion: {malformed}")
    errors = auth.get_errors()
    if errors or not auth.is_authenticated():
        return fail(auth.get_last_error_reason() or "; ".join(errors) or "no assertion")

    name_id = auth.get_nameid()
    if not name_id:
        return fail("assertion carried no NameID")
    attributes = auth.get_attributes()

    identity = SamlIdentity.objects.filter(name_id=name_id).select_related("user").first()
    if identity is None:
        user = _synced_account(cfg, attributes)
        if user is None:
            if not cfg.allow_new_users:
                return fail(f"{name_id} is not a known identity and new users are not allowed")
            user = _provision_user(cfg, name_id, attributes)
        identity = SamlIdentity.objects.create(user=user, name_id=name_id)
    user = identity.user
    if not user.is_active:
        return fail(f"local user {user.pk} is inactive")

    nxt = request.session.pop(_NEXT_SESSION_KEY, "") or "/"
    if mfa_conf.required(user) and not mfa_conf.trusts_idp("saml"):
        return mfa_begin(request, user, nxt, _BACKEND)
    login(request, user, backend=_BACKEND)
    return redirect(nxt)


def _use_up(request_id) -> bool:
    """Record *request_id* as answered; False if it already was."""
    cutoff = timezone.now() - timedelta(seconds=_REQUEST_TTL)
    SamlUsedRequest.objects.filter(used_at__lt=cutoff).delete()
    try:
        with transaction.atomic():
            SamlUsedRequest.objects.create(request_id=request_id)
    except IntegrityError:
        return False
    return True


def _expired(answer):
    """Expire the pending-id cookie on every answer, whatever the outcome. A
    browser ignores an ordinary deletion for a SameSite=None cookie, so clear it
    the way it was set; Django adds Secure itself."""
    answer.delete_cookie(REQUEST_COOKIE, samesite="None")
    return answer


def metadata(request):
    """Our service-provider metadata, for pasting into the IdP."""
    if not service.active():
        raise Http404

    xml = OneLogin_Saml2_Settings(service.settings_dict(request), sp_validation_only=True)
    return HttpResponse(xml.get_sp_metadata(), content_type="application/samlmetadata+xml")


def saml_settings(request):
    locked = business_page(request, "saml", what="SAML sign-in")
    if locked is not None:
        return locked
    return _settings_view(request)


@admin_required
def _settings_view(request):
    cfg = SamlConfig.get_solo()
    if request.method == "POST":
        form = SamlConfigForm(request.POST, instance=cfg)
        if form.is_valid():
            form.save()
            messages.success(request, "SAML settings saved.")
        else:
            for error in sorted(
                text for field_errors in form.errors.values() for text in field_errors
            ):
                messages.error(request, error)
        return redirect("console:saml_settings")

    return render(
        request,
        "saml/settings.html",
        {
            "form": SamlConfigForm(instance=cfg),
            "config": cfg,
            "entity_id": service.sp_entity_id(request),
            "acs_url": service.acs_url(request),
            "metadata_url": service.sp_entity_id(request),
            "metadata_ready": service.active(),
            "section": "saml",
        },
    )


def _attribute(attributes: dict, key: str) -> str:
    values = attributes.get(key) or []
    return str(values[0]) if values else ""


def _synced_account(cfg, attributes):
    """The account the directory sync made for this person, unless somebody
    has signed in to it already."""
    from apps.imports.directory_sync import account_for

    directory_id = _attribute(attributes, cfg.directory_id_attribute).strip()
    if not cfg.link_synced_accounts or not directory_id:
        return None
    user = account_for(directory_id)
    if user is None or SamlIdentity.objects.filter(user=user).exists():
        return None
    logger.info("linked synced user %s to its first SAML sign-in", user.pk)
    return user


def _provision_user(cfg, name_id: str, attributes: dict):
    """First SSO sign-in for this human: create a local user.

    Username prefers the assertion's email local part, dodging collisions
    with a short suffix — an existing local "alice" is a DIFFERENT account
    than the IdP's alice unless an admin links them by hand.
    """
    User = get_user_model()
    email = _attribute(attributes, cfg.email_attribute)
    base = ((email.split("@")[0] if email else "") or name_id)[:140] or "saml-user"
    username = base
    n = 2
    while User.objects.filter(username=username).exists():
        username = f"{base}-{n}"
        n += 1
    user = User.objects.create_user(username=username, email=email, role=cfg.new_user_role)
    user.set_unusable_password()  # the IdP is this account's only way in
    name = _attribute(attributes, cfg.name_attribute).strip()
    if name:
        user.first_name = name.split(" ")[0][:150]
        user.last_name = " ".join(name.split(" ")[1:])[:150]
    user.save()
    logger.info("provisioned local user %s for saml:%s", username, name_id)
    return user
