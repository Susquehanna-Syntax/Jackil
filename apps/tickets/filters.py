"""Filtering the ticket list, shared by the ticket-list view and widgets.

Lives apart from ``views`` because phase-02's widgets apply a saved view's
encoded querystring to a queryset without going through an HTTP request.
"""

from django.db.models import Q

from .models import Ticket


def tag_matches(search):
    """Tickets with a tag containing *search*. A subquery, not a join, so a
    ticket with two matching tags is still one row."""
    tagged = Ticket.tags.through.objects.filter(tag__name__icontains=search)
    return Q(pk__in=tagged.values("ticket_id"))


def filter_tickets(qs, params, user):
    """Apply the ticket list's query-string filters to *qs*.

    ``params`` is any mapping with ``.get`` — a ``QueryDict`` from a real
    request, or one built from a saved view's stored querystring.
    """
    status = params.get("status")
    priority = params.get("priority")
    ticket_type = params.get("type")
    assigned = params.get("assigned")
    search = (params.get("search") or "").strip()

    if status:
        qs = qs.filter(status=status)
    if priority:
        qs = qs.filter(priority=priority)
    if ticket_type:
        qs = qs.filter(ticket_type=ticket_type)
    if assigned == "mine":
        qs = qs.filter(Q(assigned_to=user) | Q(assigned_users=user)).distinct()
    elif assigned == "unassigned":
        qs = qs.filter(assigned_to__isnull=True, assigned_users__isnull=True).distinct()
    elif assigned == "approval":
        qs = qs.filter(approvals__approver=user, approvals__status="pending")
    if search:
        qs = qs.filter(
            Q(title__icontains=search) | Q(description__icontains=search) | tag_matches(search)
        )
    return qs
