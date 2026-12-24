"""Telling staff about something in the CRM, in Jackil and by email."""

from django.urls import reverse

from apps.inbox.models import Inbox
from apps.notifications.email import queue_mail, render_notice, wants
from apps.notifications.service import notify
from apps.tenancy.addresses import mailed_url
from apps.tenancy.models import Organization


def tell(person, text, event, company, page, context):
    """*page* is the URL name and arguments of the page it is about."""
    name, kwargs = page
    notify(person, text, organization=company, link=reverse(name, kwargs=kwargs))
    if not wants(person, event):
        return
    # From the consultancy's own inbox: a client's is for its customers.
    home = Organization.default()
    context = {**context, "company": company, "url": mailed_url(home, name, **kwargs)}
    subject, body = render_notice(event, context)
    queue_mail(Inbox.get_default(home), person.email, subject, body)
