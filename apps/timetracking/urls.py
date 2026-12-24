from django.urls import path

from . import views

app_name = "timetracking"

urlpatterns = [
    path("report/", views.report, name="report"),
    path("report.csv", views.report_csv, name="report-csv"),
    path("tickets/<int:ticket_pk>/add/", views.ticket_time_add, name="ticket-time-add"),
    path("entries/<int:entry_pk>/delete/", views.ticket_time_delete, name="ticket-time-delete"),
    path("tickets/<int:ticket_pk>/timer/start/", views.timer_start, name="timer-start"),
    path("entries/<int:entry_pk>/timer/stop/", views.timer_stop, name="timer-stop"),
]
