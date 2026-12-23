from django.apps import apps
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.urls import include, path

from apps.mfa.admin_guard import admin_login_redirect
from config.features import feature_enabled

urlpatterns = [
    # Ahead of admin/: Django's own admin sign-in would skip the second factor.
    path("admin/login/", admin_login_redirect),
    path("mfa/", include("apps.mfa.urls")),
    path("admin/", admin.site.urls),
    path("", include("apps.civilsso.urls")),
    path("", include("apps.saml.urls")),
    path("", include("apps.tickets.urls", namespace="tickets")),
    path("accounts/", include("apps.accounts.urls", namespace="accounts")),
    path("", include("apps.tenancy.urls", namespace="tenancy")),
    path("inbox/", include("apps.inbox.urls", namespace="inbox")),
    path("settings/", include("apps.console.urls", namespace="console")),
    path("help/", include("apps.wiki.help_urls", namespace="help")),
    path("portal/", include("apps.portals.urls", namespace="portals")),
    path("notifications/", include("apps.notifications.urls", namespace="notifications")),
    path("dashboards/api/", include("apps.dashboards.urls", namespace="dashboards")),
    path("items/", include("apps.items.urls", namespace="items")),
    path("links/", include("apps.links.urls", namespace="links")),
    path("wiki/", include("apps.wiki.urls", namespace="wiki")),
    path("projects/", include("apps.projects.urls", namespace="projects")),
    path("api/v1/vigil/", include(("apps.vigil.api_urls", "vigil_api"))),
]

if feature_enabled("api"):
    urlpatterns.append(path("api/v1/", include("apps.api.urls", namespace="api")))
if feature_enabled("reports"):
    urlpatterns.append(path("reports/", include("apps.reports.urls", namespace="reports")))
if feature_enabled("timetracking"):
    urlpatterns.append(
        path("timetracking/", include("apps.timetracking.urls", namespace="timetracking"))
    )

if apps.is_installed("apps.crm"):  # each page answers for itself without Business
    urlpatterns.append(path("crm/", include("apps.crm.urls", namespace="crm")))
    urlpatterns.append(
        path("reports/clients/", include("apps.crm.client_report_urls", namespace="client_reports"))
    )
    urlpatterns.append(path("", include("apps.crm.public_urls", namespace="quotes")))

if settings.DEBUG:
    urlpatterns += static(settings.STATIC_URL, document_root=settings.STATICFILES_DIRS[0])
    # MEDIA_URL is deliberately not served, even in DEBUG: ticket and wiki
    # attachments go through their own views, which check who may see them.
