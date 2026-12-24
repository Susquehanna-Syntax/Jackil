"""Open-core feature registry.

Optional apps are identified by slug and reported through :func:`feature_enabled`
so the open core degrades gracefully when one is absent. The check is
import-free: it only consults the app registry, never imports the optional app.

The SQSY Business slugs follow the edition, worked
out from the licence on the linked Vigil (``apps.licensing.service``). The set
is duplicated here so this module stays importable at URL-import time without
pulling in the licensing app; a test keeps the two copies equal.
"""

from django.apps import apps as django_apps

# feature slug -> app config name
FEATURE_APPS = {
    "sla": "apps.sla",
    "automation": "apps.automation",
    "api": "apps.api",
    "reports": "apps.reports",
    "customfields": "apps.customfields",
    "timetracking": "apps.timetracking",
    "crm": "apps.crm",
}

# Duplicated from apps.licensing.service.BUSINESS_FEATURES on purpose; keep equal.
BUSINESS_FEATURES = frozenset(
    {
        "portal_branding",
        "saml",
        "csv_export",
        "audit_log",
        "csat",
        "white_label",
        "crm",
    }
)


def feature_enabled(slug):
    """True when ``slug`` is on: Business slugs follow the licence, app slugs the registry."""
    app = FEATURE_APPS.get(slug)
    if slug in BUSINESS_FEATURES and (app is None or django_apps.is_installed(app)):
        from apps.licensing import service

        return service.has_feature(slug)
    return slug not in BUSINESS_FEATURES and django_apps.is_installed(app or slug)


def enabled_features():
    """The enabled optional apps that follow no licence; see ``business`` in
    config/context_processors.py for the ones that do."""
    return {s for s in FEATURE_APPS if s not in BUSINESS_FEATURES and feature_enabled(s)}
