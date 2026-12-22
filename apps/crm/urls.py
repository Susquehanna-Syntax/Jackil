from django.urls import path

from . import views

app_name = "crm"

urlpatterns = [
    path("companies/", views.company_list, name="company_list"),
    path("companies/new/", views.company_create, name="company_create"),
    path("company/<slug:slug>/", views.company_detail, name="company_detail"),
    path("company/<slug:slug>/edit/", views.company_edit, name="company_edit"),
    path("company/<slug:slug>/contacts/new/", views.contact_create, name="contact_create"),
    path("company/<slug:slug>/timeline/", views.company_timeline, name="company_timeline"),
    path("company/<slug:slug>/log/", views.activity_log, name="activity_log"),
    path("company/<slug:slug>/follow-up/", views.follow_up_create, name="follow_up_create"),
    path("company/<slug:slug>/deals/new/", views.deal_create, name="company_deal_create"),
    path("pipeline/", views.pipeline, name="pipeline"),
    path("forecast/", views.forecast, name="forecast"),
    path("deals/new/", views.deal_create, name="deal_create"),
    path("deals/<int:pk>/", views.deal_detail, name="deal_detail"),
    path("deals/<int:pk>/edit/", views.deal_edit, name="deal_edit"),
    path("deals/<int:pk>/move/", views.deal_move, name="deal_move"),
    path("deals/<int:pk>/delete/", views.deal_delete, name="deal_delete"),
    path("follow-ups/", views.follow_ups, name="follow_ups"),
    path("follow-ups/<int:pk>/done/", views.follow_up_done, name="follow_up_done"),
    path("activity/<int:pk>/", views.activity_edit, name="activity_edit"),
    path("activity/<int:pk>/delete/", views.activity_delete, name="activity_delete"),
    path("contacts/<int:pk>/", views.contact_detail, name="contact_detail"),
    path("contacts/<int:pk>/edit/", views.contact_edit, name="contact_edit"),
]
