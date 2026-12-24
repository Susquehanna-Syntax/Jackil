"""Tickets that look like the one somebody is writing (issue #52). A hint only."""

from datetime import timedelta
from difflib import SequenceMatcher

from django.utils import timezone

from .models import Ticket
from .services import CLOSED_STATUSES

ALIKE = 0.8
SHORTEST_TITLE = 4
#: Newest first; comparing titles is slow.
COMPARED = 200
SHOWN = 3


def find_possible_duplicates(requester, title, organization, window_days=7):
    """The requester's own open tickets of the last days with a similar title."""
    title = title.strip().lower()
    if len(title) < SHORTEST_TITLE:
        return []
    since = timezone.now() - timedelta(days=window_days)
    tickets = (
        Ticket.objects.for_org(organization)
        .filter(created_by=requester, created_at__gte=since)
        .exclude(status__in=CLOSED_STATUSES)
    )
    alike = [
        ticket
        for ticket in tickets.order_by("-created_at")[:COMPARED]
        if SequenceMatcher(None, title, ticket.title.strip().lower()).ratio() >= ALIKE
    ]
    return alike[:SHOWN]
