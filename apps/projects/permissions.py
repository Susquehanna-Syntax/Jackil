"""Projects: who may see the tracker, and who may see what anything costs."""

from django.shortcuts import get_object_or_404

from apps.tenancy.access import staff_of

from .models import CostSettings, Issue, Project


def can_see_projects(user) -> bool:
    return getattr(user, "role", None) in ("agent", "admin")


def can_admin_projects(user) -> bool:
    return getattr(user, "role", None) == "admin"


def can_see_cost(user) -> bool:
    """Costs are off for agents until an admin says otherwise."""
    role = getattr(user, "role", None)
    if role == "admin":
        return True
    if role == "agent":
        return CostSettings.get_solo().show_cost_totals_to_agents
    return False


def can_see_rates(user) -> bool:
    """Wages and hours-per-point are admin-only, whatever the cost setting says."""
    return getattr(user, "role", None) == "admin"


def staff_users(organization):
    """Everyone who may be a lead, an assignee or a filter choice."""
    return staff_of(organization).order_by("username")


def project_or_404(request, key):
    return get_object_or_404(Project.objects.for_org(request.organization), key=key.upper())


def issue_or_404(request, ref, *related):
    """The issue ``(KEY, n)`` of the current organization."""
    key, number = ref
    issues = Issue.objects.for_org(request.organization).select_related("project", *related)
    return get_object_or_404(issues, project__key=key.upper(), number=number)
