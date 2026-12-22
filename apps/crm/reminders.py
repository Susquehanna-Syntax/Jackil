"""Tells people about their follow-ups, once, shortly before each is due."""

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.licensing import service as licensing
from apps.tenancy.access import staff_of

from .models import Activity
from .notices import tell

logger = logging.getLogger("jackil.crm")

LEAD = timedelta(minutes=15)


def send_reminders():
    """Remind the owners of what is due or overdue. Returns how many."""
    if not licensing.has_feature("crm"):
        return 0
    due = Activity.objects.filter(
        kind=Activity.TASK,
        done_at=None,
        reminded_at=None,
        due_at__lte=timezone.now() + LEAD,
        owner__is_active=True,
    )
    sent = 0
    for task in due.select_related("owner", "organization").order_by("due_at"):
        try:
            sent += _remind(task)
        except Exception:
            # The others are still to be told.
            logger.exception("reminder for follow-up %s failed", task.pk)
    return sent


@transaction.atomic
def _remind(task):
    if not staff_of(task.organization).filter(pk=task.owner_id).exists():
        return False
    unsent = Activity.objects.filter(pk=task.pk, done_at=None, reminded_at=None)
    if not unsent.update(reminded_at=timezone.now()):
        return False
    company = task.organization
    text = f"Follow-up due: {task.subject} ({company.name})"
    page = ("crm:company_detail", {"slug": company.slug})
    tell(task.owner, text, "follow_up", company, page, {"task": task})
    return True
