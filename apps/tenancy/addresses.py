"""The addresses an organization's customers use (issue #16)."""

from django.conf import settings
from django.urls import get_script_prefix, reverse


def path_in(request, organization, name, **kwargs):
    """The path of a page of *organization*, naming it when the request is in another."""
    path = reverse(name, kwargs=kwargs)
    if organization == request.organization:
        return path
    return f"/o/{organization.slug}{_plain(request, path)}"


def _plain(request, path):
    """*path* without the /o/<slug> of the page being served."""
    return path.removeprefix(request.organization_prefix)


def mailed_url(organization, name, **kwargs):
    """The whole address of a page of *organization* for an email. No request is
    involved: the page an agent replies from says nothing about the customer's."""
    path = reverse(name, kwargs=kwargs).removeprefix(get_script_prefix())
    if organization.custom_domain:
        return f"https://{organization.custom_domain}/{path}"
    if not organization.is_default:
        path = f"o/{organization.slug}/{path}"
    return f"{settings.SITE_URL.rstrip('/')}/{path}"


def customer_url(request, name, **kwargs):
    """The whole address of a page as *request.organization*'s customers open it:
    on its own domain, else under /o/<slug>/. The default organization keeps the
    plain address it always had."""
    organization = request.organization
    path = _plain(request, reverse(name, kwargs=kwargs))
    if organization.custom_domain:
        return f"{request.scheme}://{organization.custom_domain}{path}"
    if not organization.is_default:
        path = f"/o/{organization.slug}{path}"
    return request.build_absolute_uri(path)
