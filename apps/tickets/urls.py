from django.urls import path

from . import audit, group_views, views

app_name = "tickets"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("my-tickets/", views.customer_tickets, name="customer_tickets"),
    path("tickets/", views.ticket_list, name="ticket_list"),
    path("tickets/views/save/", views.saved_view_create, name="saved_view_create"),
    path("tickets/views/<int:pk>/delete/", views.saved_view_delete, name="saved_view_delete"),
    path("tickets/create/", views.ticket_create, name="ticket_create"),
    path("tickets/bulk/", group_views.ticket_bulk, name="ticket_bulk"),
    path("tickets/merge/", group_views.ticket_merge, name="ticket_merge"),
    path("tickets/duplicates/", views.ticket_duplicates, name="ticket_duplicates"),
    path("tickets/<int:pk>/split/", group_views.ticket_split, name="ticket_split"),
    path("tickets/<int:pk>/parent/", group_views.ticket_parent, name="ticket_parent"),
    path("tickets/<int:pk>/presence/", group_views.ticket_presence, name="ticket_presence"),
    path("tickets/<int:pk>/", views.ticket_detail, name="ticket_detail"),
    path("tickets/<int:pk>/edit/", views.ticket_edit, name="ticket_edit"),
    path("tickets/<int:pk>/assign/", views.ticket_assign, name="ticket_assign"),
    path("tickets/<int:pk>/rate/", views.ticket_rate, name="ticket_rate"),
    path("tickets/<int:pk>/watch/", views.ticket_watch, name="ticket_watch"),
    path("tickets/rate-link/<str:token>/", views.ticket_rate_link, name="ticket_rate_link"),
    path("attachment/<int:pk>/", views.attachment_download, name="attachment_download"),
    path("api/users/search/", views.user_search, name="user_search"),
    path("tickets/export.csv", views.ticket_export, name="ticket_export"),
    path("audit/", audit.audit_log, name="audit_log"),
    path("activity/", views.activity_log, name="activity_log"),
    path("search/", views.global_search, name="global_search"),
    path("api/macros/", views.macro_list, name="macro_list"),
    path("api/macros/render/", views.macro_render, name="macro_render"),
]
