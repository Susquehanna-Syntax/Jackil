from django.urls import path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerSplitView
from rest_framework.routers import DefaultRouter

from .views import IsStaff, TicketViewSet

app_name = "api"

router = DefaultRouter()
router.register("tickets", TicketViewSet, basename="ticket")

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
