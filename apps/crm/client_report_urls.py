from django.urls import path

from . import client_report_views as views

app_name = "client_reports"

urlpatterns = [
    path("", views.report_list, name="list"),
    path("new/", views.report_create, name="create"),
    path("people/", views.report_people, name="people"),
    path("<uuid:pk>/", views.report_detail, name="detail"),
    path("<uuid:pk>/edit/", views.report_edit, name="edit"),
    path("<uuid:pk>/send/", views.report_send, name="send"),
    path("<uuid:pk>/delete/", views.report_delete, name="delete"),
    path("<uuid:pk>/<int:year>/<int:month>/", views.report_page, name="page"),
]
