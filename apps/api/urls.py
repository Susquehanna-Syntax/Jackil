from django.urls import path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerSplitView
from rest_framework.routers import DefaultRouter

from .views import (
    ArticleViewSet,
    AttachmentViewSet,
    DepartmentViewSet,
    IsStaff,
    ItemViewSet,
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
