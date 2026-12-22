"""Tells people about their follow-ups, once, shortly before each is due."""

import logging
from datetime import timedelta

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from apps.inbox.models import Inbox
from apps.licensing import service as licensing
from apps.notifications.email import queue_mail, render_notice, wants
from apps.notifications.service import notify
from apps.tenancy.access import staff_of
from apps.tenancy.addresses import mailed_url
from apps.tenancy.models import Organization

from .models import Activity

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
    link = reverse("crm:company_detail", args=[company.slug])
    text = f"Follow-up due: {task.subject} ({company.name})"
    notify(task.owner, text, organization=company, link=link)
    if wants(task.owner, "follow_up"):
        # From the consultancy's own inbox: a client's is for its customers.
        home = Organization.default()
        url = mailed_url(home, "crm:company_detail", slug=company.slug)
        subject, body = render_notice("follow_up", {"task": task, "company": company, "url": url})
        queue_mail(Inbox.get_default(home), task.owner.email, subject, body)
    return True
