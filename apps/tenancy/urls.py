from django.urls import path

from . import views

app_name = "tenancy"

urlpatterns = [
    path("orgs/", views.organizations, name="organizations"),
    path("orgs/switch/", views.switch_org, name="switch_org"),
]
