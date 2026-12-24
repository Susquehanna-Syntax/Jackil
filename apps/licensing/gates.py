"""Who gets an SQSY Business feature, and the page a free Jackil shows instead."""

from django.shortcuts import render

from config.features import feature_enabled


def business_page(request, slug: str, *, what: str):
    """The "part of SQSY Business" page, status 402, or None when the feature is on.

    Callers render its return value directly: ``None`` means carry on, a
    response means stop and show why the feature is not here.
    """
    if feature_enabled(slug):
        return None
    return render(
        request,
        "licensing/business_only.html",
        {
            "what": what,
            "slug": slug,
            "is_admin": getattr(request.user, "role", "") == "admin",
        },
        status=402,
    )


def crm_figures_for(user, organization) -> bool:
    """Whether dashboards and reports of *organization* may show *user* the CRM:
    only the consultancy's own, never one a client's staff work with too. An API
    key speaks for one organization, and the CRM is about the others."""
    if not organization.is_default or not feature_enabled("crm"):
        return False
    from apps.crm.access import sees_crm

    return getattr(user, "key_organization_id", None) is None and sees_crm(user)
