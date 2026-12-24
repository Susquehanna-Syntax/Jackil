"""The automation actions that reach outside Jackil: email and webhooks (#51).

Both only add a row to a queue. Rules run inside the transaction that changes
the ticket, so nothing here may open a connection.
"""

import json

from django.core.exceptions import ValidationError
from django.core.validators import URLValidator, validate_email

from .macros import render_macro

EMAIL = "send_email"
WEBHOOK = "webhook"
TYPES = (EMAIL, WEBHOOK)
PEOPLE = ("requester", "assignee")
MAX_URL = 500


def problem_with(atype, value):
    """What is wrong with the value of one of these actions, or ''."""
    if not isinstance(value, dict):
        return "it has no settings"
    return _email_problem(value) if atype == EMAIL else _webhook_problem(value)


def _email_problem(value):
    to = value.get("to")
    if to not in PEOPLE:
        try:
            validate_email(to)
        except ValidationError:
            return "“to” must be requester, assignee or an email address"
    if not all(_text(value.get(name)) for name in ("subject", "body")):
        return "it needs a subject and a text"
    return ""


def _text(value):
    return isinstance(value, str) and value.strip()


def _webhook_problem(value):
    url = value.get("url")
    try:
        URLValidator(schemes=["http", "https"])(url)
    except ValidationError:
        url = ""
    if not url or len(url) > MAX_URL:
        return "the URL must start with http:// or https://"
    if not isinstance(value.get("body", {}), dict):
        return 'the JSON body must be an object, such as {"text": "{{ticket.key}}"}'
    return ""


def run(atype, value, ticket, actor):
    """Queue one action. Returns whether it was, and says on the ticket why not."""
    from apps.tickets.services import record_system_event

    what = "email" if atype == EMAIL else "webhook"
    problem = problem_with(atype, value)
    if not problem:
        queue = _queue_email if atype == EMAIL else _queue_webhook
        problem = queue(value, ticket, actor)
    if problem:
        record_system_event(ticket, actor, f"Automation {what} not sent: {problem}")
    return not problem


def _queue_email(value, ticket, actor):
    from apps.inbox.email_service import recipient_for
    from apps.notifications.email import queue_notice
    from apps.tickets.services import record_system_event

    to = value["to"]
    if to == "requester":
        address = recipient_for(ticket)
    elif to == "assignee":
        person = ticket.assigned_to
        address = person.email if person and person.is_active else ""
    else:
        address = to
    subject, body = (render_macro(value[name], ticket, actor)[0] for name in ("subject", "body"))
    notice = queue_notice(ticket, address, subject, body)
    if notice is None:
        return f"no address to reach {to}, or no inbox to send from"
    # Never the address of a person. The outbox reports on this event if the
    # mail server refuses the email.
    name = f"the {to}" if to in PEOPLE else to
    event = record_system_event(ticket, actor, f"Automation emailed {name}")
    event.email_status = "queued"
    event.save(update_fields=["email_status"])
    notice.message = event
    notice.save(update_fields=["message"])
    return ""


def _queue_webhook(value, ticket, actor):
    from apps.api.models import WebhookDelivery
    from apps.api.webhooks import ticket_payload

    body = _fill(value.get("body"), ticket, actor) or ticket_payload("automation", ticket)
    WebhookDelivery.objects.create(
        url=value["url"], event="automation", ticket_id=ticket.pk, payload=json.dumps(body)
    )
    return ""


def _fill(value, ticket, actor):
    """*value*, any JSON, with the placeholders in its texts filled in."""
    if isinstance(value, str):
        return render_macro(value, ticket, actor)[0]
    if isinstance(value, list):
        return [_fill(each, ticket, actor) for each in value]
    if isinstance(value, dict):
        return {key: _fill(each, ticket, actor) for key, each in value.items()}
    return value
