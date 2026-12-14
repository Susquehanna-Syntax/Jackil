from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.views.decorators.http import require_POST

from apps.tickets.models import Ticket
from config.features import feature_enabled

from . import permissions
from .forms import TimeEntryForm
from .models import TimeEntry


def _require_feature():
    # URLs are gated at import time too; this covers the app being installed
    # while the feature is reported off (and makes the 404 testable).
    if not feature_enabled("timetracking"):
        raise Http404


@login_required
@require_POST
def ticket_time_add(request, ticket_pk):
    _require_feature()
    ticket = get_object_or_404(Ticket, pk=ticket_pk)
    if not permissions.can_log_time(request.user, ticket):
        raise PermissionDenied
    form = TimeEntryForm(request.POST)
    if not form.is_valid():
        for field_errors in form.errors.values():
            for error in field_errors:
                messages.error(request, error)
        return redirect("tickets:ticket_detail", pk=ticket.pk)
    entry = form.save(commit=False)
    entry.ticket = ticket
    entry.user = request.user
    entry.save()
    messages.success(request, "Time logged.")
    return redirect("tickets:ticket_detail", pk=ticket.pk)


@login_required
@require_POST
def ticket_time_delete(request, entry_pk):
    _require_feature()
    entry = get_object_or_404(TimeEntry, pk=entry_pk)
    if not permissions.can_edit_entry(request.user, entry):
        raise PermissionDenied
    ticket_pk = entry.ticket_id
    entry.delete()  # hard delete in this phase
    messages.success(request, "Time entry deleted.")
    return redirect("tickets:ticket_detail", pk=ticket_pk)
