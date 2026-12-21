"""Organization switching for staff (issue #16)."""

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from .access import STAFF_ROLES


def _staff_only(request):
    if request.user.role not in STAFF_ROLES:
        raise PermissionDenied


@login_required
def organizations(request):
    """The organizations this person works in, with a button to switch."""
    _staff_only(request)
    return render(request, "tenancy/organizations.html")


@login_required
@require_POST
def switch_org(request):
    """Point the session at another organization the person belongs to."""
    _staff_only(request)
    posted = request.POST.get("org_id", "")
    organization = next((org for org in request.organizations if str(org.pk) == posted), None)
    if organization is None:
        raise PermissionDenied
    request.session["org_id"] = organization.pk
    # Not the page they came from: a ticket there is a 404 after switching.
    return redirect("tickets:ticket_list")
