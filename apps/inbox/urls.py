from django.urls import path

from . import oauth_views

app_name = "inbox"

urlpatterns = [
    path("oauth/callback/", oauth_views.callback, name="oauth_callback"),
    path("oauth/<int:pk>/connect/", oauth_views.connect, name="oauth_connect"),
    path("oauth/<int:pk>/disconnect/", oauth_views.disconnect, name="oauth_disconnect"),
]
