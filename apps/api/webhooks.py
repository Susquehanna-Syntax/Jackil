"""Outbound webhooks — post a JSON payload to subscribers on ticket events.

Uses urllib (stdlib) so there is no extra dependency. Delivery is best-effort;
failures are recorded, never raised into the caller.

The POSTs do not run in the request that produced the event: once the change
commits, each event is written as a ``WebhookDelivery`` row, and the scheduler
service (``run_scheduler``, or ``manage.py deliver_webhooks`` from cron) sends
it with retries, so a slow or dead receiver cannot stall ticket creation,
status changes or email ingest.
"""

import json
import time
import urllib.error
import urllib.request

from django.db import transaction
from django.utils import timezone

WEBHOOK_TIMEOUT = 5
# Longest one deliver_due run keeps starting new attempts.
RUN_BUDGET_SECONDS = 30


def _payload(event, ticket):
    return {
        "event": event,
        "ticket": {
            "id": ticket.id,
            "title": ticket.title,
            "status": ticket.status,
            "priority": ticket.priority,
            "source": ticket.source,
            "requester_email": ticket.requester_email
            or (ticket.created_by.email if ticket.created_by_id else ""),
            "created_at": ticket.created_at.isoformat() if ticket.created_at else None,
        },
    }


def enqueue_webhooks(event, ticket):
    """Queue ``event`` for ``ticket`` once the current transaction commits.

    No network I/O happens here: that is the worker's job. The rows are written
    in an on_commit callback, so a rolled-back change queues nothing, and the
    payload is taken then, so it describes the ticket as that commit left it
    (two quick status changes send two different statuses). Outside a
    transaction the callback runs at once.
    """
    if ticket.pk is None:
        return
    transaction.on_commit(lambda: _queue(event, ticket))


def _queue(event, ticket):
    from .models import Webhook, WebhookDelivery

    hooks = list(Webhook.objects.filter(is_active=True, event=event))
    if not hooks:
        return 0
    body = json.dumps(_payload(event, ticket))
    WebhookDelivery.objects.bulk_create(
        [
            WebhookDelivery(webhook_id=hook.pk, event=event, ticket_id=ticket.pk, payload=body)
            for hook in hooks
        ]
    )
    return len(hooks)


def send(delivery, timeout=WEBHOOK_TIMEOUT):
    """POST one claimed delivery. Returns the HTTP status; raises on failure."""
    from .models import Webhook

    url = Webhook.objects.filter(pk=delivery.webhook_id).values_list("url", flat=True).first()
    if not url:
        raise urllib.error.URLError("webhook removed")
    req = urllib.request.Request(
        url,
        data=delivery.payload.encode(),
        headers={"Content-Type": "application/json", "X-Jackil-Event": delivery.event},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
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
        delivery.finish_success()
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
