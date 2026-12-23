"""Outbound webhooks — post a JSON payload to subscribers on ticket events.

Uses urllib (stdlib) so there is no extra dependency. Delivery is best-effort;
failures are recorded, never raised into the caller.

The POSTs do not run in the request that produced the event: once the change
commits, each event is written as a ``WebhookDelivery`` row, and the scheduler
service (``run_scheduler``, or ``manage.py deliver_webhooks`` from cron) sends
it with retries, so a slow or dead receiver cannot stall ticket creation,
status changes or email ingest.
"""

import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .outbound import open_url

WEBHOOK_TIMEOUT = 5
# Longest one deliver_due run keeps starting new attempts.
RUN_BUDGET_SECONDS = 30


def ticket_payload(event, ticket, **details):
    return {
        "event": event,
        **details,
        "ticket": {
            "id": ticket.id,
            "key": ticket.display_key,
            "title": ticket.title,
            "status": ticket.status,
            "priority": ticket.priority,
            "type": ticket.ticket_type,
            "source": ticket.source,
            "requester_email": ticket.requester_email
            or (ticket.created_by.email if ticket.created_by_id else ""),
            "created_at": ticket.created_at.isoformat() if ticket.created_at else None,
        },
    }


def enqueue_webhooks(event, ticket, **details):
    """Queue ``event`` for ``ticket`` once the current transaction commits, with
    *details* of what happened next to the ticket in the payload.

    No network I/O happens here: that is the worker's job. The rows are written
    in an on_commit callback, so a rolled-back change queues nothing, and the
    payload is taken then, so it describes the ticket as that commit left it
    (two quick status changes send two different statuses). Outside a
    transaction the callback runs at once.
    """
    if ticket.pk is None:
        return
    # Wait for the commit: before it, another process cannot see the ticket yet.
    transaction.on_commit(lambda: _queue(event, ticket, details))


def _queue(event, ticket, details):
    from .models import Webhook, WebhookDelivery

    # Only the ids: reading the secret here would make every new ticket fail
    # if it could not be decrypted.
    own = Webhook.objects.filter(organization=ticket.organization_id)
    active = own.filter(is_active=True).only("pk", "events")
    hooks = [hook.pk for hook in active if hook.wants(event)]
    if not hooks:
        return 0
    body = json.dumps(ticket_payload(event, ticket, **details))
    WebhookDelivery.objects.bulk_create(
        [
            WebhookDelivery(webhook_id=hook, event=event, ticket_id=ticket.pk, payload=body)
            for hook in hooks
        ]
    )
    return len(hooks)


def sign(secret, timestamp, body: bytes) -> str:
    """``sha256=<hexdigest>`` HMAC of ``"<timestamp>." + body`` (issue #42).

    The timestamp is inside the signed message, so a captured POST cannot be
    replayed once it falls outside the receiver's tolerance window.
    """
    message = f"{timestamp}.".encode() + body
    return "sha256=" + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def send(delivery, timeout=WEBHOOK_TIMEOUT):
    """POST one claimed delivery. Returns the HTTP status; raises on failure."""
    from .models import Webhook

    # Signed over exactly these bytes, so any change in transit fails verification.
    body = delivery.payload.encode()
    timestamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        "X-Jackil-Event": delivery.event,
        "X-Jackil-Timestamp": timestamp,
        "X-Jackil-Delivery": str(delivery.uid),
    }
    allow_private = settings.AUTOMATION_WEBHOOK_ALLOW_PRIVATE
    url = delivery.url
    if not url:
        hooks = Webhook.objects.select_related("organization")
        hook = hooks.filter(pk=delivery.webhook_id).first()
        if not hook:
            raise urllib.error.URLError("webhook removed")
        url = hook.url
        headers["X-Jackil-Signature"] = sign(hook.secret, timestamp, body)
        # The default organization runs this server, and its webhooks have
        # always been able to reach the local network.
        allow_private = allow_private or hook.organization.is_default
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with open_url(req, timeout, allow_private=allow_private) as resp:
        return f"{resp.status}"


def deliver(delivery, timeout=WEBHOOK_TIMEOUT):
    """Attempt one due delivery and record the outcome. Returns True on success."""
    from .models import Webhook

    if not delivery.claim():
        return False
    try:
        status = send(delivery, timeout=timeout)
    except urllib.error.HTTPError as exc:
        detail = f"http {exc.code}"
    except urllib.error.URLError as exc:
        detail = f"error: {exc.reason}"[:40]
    except Exception as exc:  # noqa: BLE001 — a dead receiver must not kill the worker
        detail = f"error: {exc}"[:40]
    else:
        delivery.finish_success(status)
        Webhook.objects.filter(pk=delivery.webhook_id).update(
            last_fired_at=timezone.now(), last_status=status
        )
        return True
    delivery.schedule_retry_or_fail(detail)
    Webhook.objects.filter(pk=delivery.webhook_id).update(
        last_fired_at=timezone.now(), last_status=detail[:60]
    )
    return False


def deliver_due(limit=20, timeout=WEBHOOK_TIMEOUT, budget=RUN_BUDGET_SECONDS):
    """Send due deliveries, up to ``limit``. Returns (delivered, failed).

    No new attempt starts once ``budget`` seconds have passed, so one run stays
    short even when receivers are slow; the rest wait for the next run. Failed
    attempts are rescheduled with a growing backoff until the delivery runs out
    of attempts.
    """
    from .models import WebhookDelivery

    started = time.monotonic()
    delivered = failed = 0
    for delivery in WebhookDelivery.due(limit=limit):
        if time.monotonic() - started >= budget:
            break
        if deliver(delivery, timeout=timeout):
            delivered += 1
        else:
            failed += 1
    return delivered, failed
