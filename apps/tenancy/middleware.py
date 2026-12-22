"""Resolve the request's organization (issue #16)."""

from django.contrib.auth.models import AnonymousUser
from django.http import Http404, HttpResponseRedirect
from django.http.request import split_domain_port
from django.shortcuts import render
from django.urls import get_script_prefix, resolve, reverse, set_script_prefix
from django.utils.encoding import escape_uri_path

from .access import STAFF_ROLES, organizations_for
from .models import MAIN_DOMAIN, Organization

#: Addresses other systems hold (an identity provider, an API client) or that
#: serve the whole instance. They exist once, never under /o/<slug>/.
SHARED_PATHS = ("/admin/", "/api/v1/", "/accounts/civil/", "/saml/", "/orgs/")


class PreservingRedirect(HttpResponseRedirect):
    """A redirect the browser repeats with the same method and body."""

    status_code = 307


class OrganizationAddressMiddleware:
    """Work out which organization the *address* names, before anything reads it.

    ``help.acme.com`` names the organization with that custom domain, and
    ``/o/acme/tickets/`` the one with that slug. The ``/o/acme`` part becomes the
    script prefix, so the rest of Jackil sees ``/tickets/`` and every link it
    builds stays under the same address.

    ``request.addressed_organization`` only says what was asked for. Whether the
    person may see it is CurrentOrganizationMiddleware's decision.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        domain, _port = split_domain_port(request.get_host())
        by_domain = None
        if domain != MAIN_DOMAIN:
            by_domain = Organization.objects.filter(custom_domain=domain).first()
        request.addressed_organization = by_domain
        request.organization_prefix = ""
        if not request.path_info.startswith("/o/"):
            return self.get_response(request)

        slug, _, rest = request.path_info.removeprefix("/o/").partition("/")
        path = f"/{rest}"
        organization = Organization.objects.filter(slug=slug).first()
        if organization is None or by_domain not in (None, organization):
            raise Http404("No such organization.")
        if path.startswith(SHARED_PATHS):
            query = request.META.get("QUERY_STRING", "")
            return PreservingRedirect(
                get_script_prefix().rstrip("/")
                + escape_uri_path(path)
                + (f"?{query}" if query else "")
            )
        request.addressed_organization = organization
        request.organization_prefix = f"/o/{slug}"
        request.path_info = path
        outer = get_script_prefix()
        set_script_prefix(f"{outer.rstrip('/')}/o/{slug}/")
        try:
            return self.get_response(request)
        finally:
            set_script_prefix(outer)


class CurrentOrganizationMiddleware:
    """Set ``request.organization`` and ``request.organizations``.

    An address that names an organization decides, for those who belong to it;
    everyone else signed in gets a 404 there. Otherwise it is the one their
    session last switched to, or their home. Views must never take an
    organization from a query string or a form field.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        request.organizations = list(organizations_for(user)) if user.is_authenticated else []
        addressed = request.addressed_organization
        # Nobody signed in has no organization yet; signing out always works.
        if addressed is None or not user.is_authenticated or self._is_sign_out(request):
            request.organization = self.current(request)
            return self.get_response(request)
        if addressed not in request.organizations:
            request.organization = None
            if self._is_by_link(request):
                # For this one request: they stay signed in where they belong.
                request.user, request.organizations = AnonymousUser(), []
                return self.get_response(request)
            return render(request, "tenancy/not_yours.html", {"addressed": addressed}, status=404)
        request.organization = addressed
        if not request.organization_prefix:
            # On the organization's own domain there is no other to switch to.
            request.organizations = [addressed]
        if user.role in STAFF_ROLES and request.session.get("org_id") != addressed.pk:
            # Pages outside the address go on in the organization they came from.
            request.session["org_id"] = addressed.pk
        return self.get_response(request)

    @staticmethod
    def _is_by_link(request):
        try:
            return getattr(resolve(request.path_info).func, "by_link", False)
        except Http404:
            return False

    @staticmethod
    def _is_sign_out(request):
        return request.path == reverse("accounts:logout")

    def current(self, request):
        by_id = {org.pk: org for org in request.organizations}
        if not by_id:
            return None
        chosen = by_id.get(request.session.get("org_id"))
        return chosen or by_id.get(request.user.organization_id) or request.organizations[0]
