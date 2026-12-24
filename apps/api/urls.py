from django.urls import path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerSplitView
from rest_framework.routers import DefaultRouter

from config.features import feature_enabled

from .views import (
    ArticleViewSet,
    AttachmentViewSet,
    DepartmentViewSet,
    IsStaff,
    IssueViewSet,
    ItemViewSet,
    ProjectViewSet,
    TicketViewSet,
    UserViewSet,
)

app_name = "api"

router = DefaultRouter()
router.register("tickets", TicketViewSet, basename="ticket")
router.register("attachments", AttachmentViewSet, basename="attachment")
router.register("departments", DepartmentViewSet, basename="department")
router.register("users", UserViewSet, basename="user")
router.register("kb/articles", ArticleViewSet, basename="article")
router.register("items", ItemViewSet, basename="item")
router.register("projects", ProjectViewSet, basename="project")
router.register("issues", IssueViewSet, basename="issue")
if feature_enabled("timetracking"):
    # Imported here: without the app its models cannot be.
    from apps.timetracking.api import TimeEntryViewSet

    router.register("time", TimeEntryViewSet, basename="time")

urlpatterns = [
    *router.urls,
    path(
        "schema/",
        SpectacularAPIView.as_view(permission_classes=[IsStaff]),
        name="schema",
    ),
    path(
        "docs/",
        SpectacularSwaggerSplitView.as_view(permission_classes=[IsStaff], url_name="api:schema"),
        name="docs",
    ),
]
