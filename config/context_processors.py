from django.apps import apps

from .features import BUSINESS_FEATURES, enabled_features, feature_enabled


def features(request):
    """Expose the set of enabled optional-app slugs to every template."""
    return {"enabled_features": enabled_features()}


def csp(request):
    """The per-request CSP nonce set by config.csp; empty when CSP is off."""
    return {"csp_nonce": getattr(request, "csp_nonce", "")}


def business(request):
    """The SQSY Business slugs switched on by the licence; empty on any error."""
    try:
        return {"business_features": {s for s in BUSINESS_FEATURES if feature_enabled(s)}}
    except Exception:
        return {"business_features": set()}


def client(request):
    """Who the CRM's links are for: a client with something to look at, and the
    consultancy's staff. Asked only by the sidebar."""

    def has_billing():
        if not (apps.is_installed("apps.crm") and feature_enabled("crm")):
            return False
        from apps.crm import access

        user = request.user
        found = (access.quotes_for_client, access.contracts_for_client, access.invoices_for_client)
        return any(rows(user).exists() for rows in found)

    def has_crm():
        if not (apps.is_installed("apps.crm") and feature_enabled("crm")):
            return False
        from apps.crm import access

        return access.sees_crm(request.user)

    return {"has_billing": has_billing, "has_crm": has_crm}
