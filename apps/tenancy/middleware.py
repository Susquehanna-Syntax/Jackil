"""Resolve the request's organization (issue #16)."""

from .access import organizations_for


class CurrentOrganizationMiddleware:
    """Set ``request.organization`` and ``request.organizations``.

    Both come from the server side only: the organizations the person belongs
    to, and which of them their session last switched to. Without a choice it is
    their home organization, or the first one they belong to. Views must never
    take an organization from a query string or a form field.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.organizations = (
            list(organizations_for(request.user)) if request.user.is_authenticated else []
        )
        request.organization = self.current(request)
        return self.get_response(request)

    def current(self, request):
        by_id = {org.pk: org for org in request.organizations}
        if not by_id:
            return None
        chosen = by_id.get(request.session.get("org_id"))
        return chosen or by_id.get(request.user.organization_id) or request.organizations[0]
