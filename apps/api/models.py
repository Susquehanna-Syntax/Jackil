import datetime
import hashlib
import secrets
import uuid
from urllib.parse import urlsplit

from django.db import models
from django.utils import timezone

from apps.tenancy.managers import TenantManager
from apps.tenancy.models import default_organization_id
from config.crypto import EncryptedCharField

# Longest a delivery may sit claimed as ``sending`` before another worker may
# take it again — the HTTP timeout plus room for a slow connect.
DELIVERY_TIMEOUT_SECONDS = 600


class ApiKey(models.Model):
    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    name = models.CharField(max_length=120)
    prefix = models.CharField(max_length=12, blank=True, default="")
    key_hash = models.CharField(max_length=80, unique=True)
    user = models.ForeignKey("accounts.User", on_delete=models.CASCADE, related_name="api_keys")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    objects = TenantManager()

    raw_key = None  # set on create only, for one-time display; never persisted

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} ({self.masked})"

    def save(self, *args, **kwargs):
        if not self.key_hash:
            raw = self.generate_key()
            self.raw_key = raw
            self.prefix = raw[:8]
            self.key_hash = self.hash_key(raw)
        super().save(*args, **kwargs)

    @property
    def masked(self):
        return f"{self.prefix}…"

    @staticmethod
    def generate_key():
        return "jk_" + secrets.token_urlsafe(32)

    @staticmethod
    def hash_key(raw):
        return "sha256$" + hashlib.sha256(raw.encode()).hexdigest()


def new_ticket_only():
    return ["ticket.created"]


class Webhook(models.Model):
    EVENT_CHOICES = [
        ("*", "Every event, also ones added later"),
        ("ticket.created", "Ticket created"),
        ("ticket.replied", "Reply added"),
        ("ticket.status_changed", "Status changed"),
        ("ticket.priority_changed", "Priority changed"),
        ("ticket.rated", "Ticket rated"),
        ("sla.breached", "SLA target missed"),
        # What ticket.status_changed was called first; still sent with it.
        ("ticket.updated", "Status changed (old name)"),
    ]
    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    name = models.CharField(max_length=120)
    url = models.URLField(max_length=500)
    #: Names from EVENT_CHOICES.
    events = models.JSONField(default=new_ticket_only)
    # Issue #42: HMAC key for signed deliveries, encrypted at rest (issue #12).
    secret = EncryptedCharField(max_length=512, blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_fired_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=60, blank=True, default="")

    objects = TenantManager()

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} → {self.url}"

    def save(self, *args, **kwargs):
        # A deferred secret stays unread: it may not decrypt (see secret_hint).
        if not self.__dict__.get("secret", True):
            self.secret = secrets.token_urlsafe(32)
        super().save(*args, **kwargs)

    def wants(self, event):
        # The old name says nothing that ticket.status_changed does not.
        return event in self.events or ("*" in self.events and event != "ticket.updated")

    @property
    def event_labels(self):
        return [label for name, label in self.EVENT_CHOICES if name in self.events]

    @property
    def secret_hint(self):
        """The last 4 characters, which are safe to show.

        Empty when the secret cannot be decrypted, as after a restore without
        the encryption key; rotating it repairs the webhook.
        """
        try:
            return self.secret[-4:]
        except ValueError:
            return ""


def _retry_in(attempts, now=None):
    """When to retry after ``attempts`` failures: 30s, then doubling to ~4h."""
    if now is None:
        now = timezone.now()
    seconds = min(30 * 2 ** max(attempts - 1, 0), 4 * 60 * 60)
    return now + datetime.timedelta(seconds=seconds)


def _worker_deadline(now=None):
    """Claims stamped before this were left by a worker that died."""
    return (now or timezone.now()) - datetime.timedelta(seconds=DELIVERY_TIMEOUT_SECONDS)


class WebhookDelivery(models.Model):
    """One outbound webhook POST, queued at commit time and sent by a worker."""

    STATUS_CHOICES = [
        ("queued", "Queued"),
        ("sending", "Sending"),
        ("sent", "Sent"),
        ("retry", "Waiting to retry"),
        ("failed", "Failed (attempts exhausted)"),
    ]

    webhook = models.ForeignKey(
        Webhook, on_delete=models.CASCADE, related_name="deliveries", null=True, blank=True
    )
    #: Where an automation rule sends to, which has no webhook of its own (#51).
    url = models.URLField(max_length=500, blank=True, default="")
    #: Sent as X-Jackil-Delivery. Every retry repeats it, so a receiver that
    #: got the first attempt can drop the second.
    uid = models.UUIDField(default=uuid.uuid4, editable=False)
    event = models.CharField(max_length=30)
    ticket_id = models.BigIntegerField(null=True, blank=True)
    payload = models.TextField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="queued")
    attempts = models.PositiveIntegerField(default=0)
    max_attempts = models.PositiveIntegerField(default=5)
    next_attempt_at = models.DateTimeField(db_index=True, default=timezone.now)
    last_error = models.CharField(max_length=80, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.event} → {self.webhook_id or self.url} ({self.status})"

    @classmethod
    def due(cls, limit=20, now=None):
        """Deliveries this worker may take: queued, or past their backoff.

        ``reclaim_abandoned`` first returns any claim a dead worker left behind,
        so those rows show up here as ordinary retries.
        """
        now = now or timezone.now()
        cls.reclaim_abandoned(now)
        return list(
            cls.objects.filter(status__in=["queued", "retry"], next_attempt_at__lte=now).order_by(
                "created_at"
            )[:limit]
        )

    @classmethod
    def reclaim_abandoned(cls, now=None):
        """Return abandoned claims to the queue so another worker can take them.

        A ``sending`` row stamped before the delivery timeout belongs to a worker
        that died mid-attempt: its HTTP call is long gone, but nothing will ever
        update it. The attempt is counted so a delivery cannot be stranded in a
        loop. Returns the number of rows released.
        """
        now = now or timezone.now()
        abandoned = list(
            cls.objects.filter(status="sending", next_attempt_at__lt=_worker_deadline(now))
        )
        for delivery in abandoned:
            delivery.schedule_retry_or_fail("worker stopped mid-attempt")
        return len(abandoned)

    def claim(self, now=None):
        """Atomically take this delivery for one attempt. False when someone else did."""
        now = now or timezone.now()
        # The new timestamp starts the abandoned-claim timeout for this attempt.
        claimed = (
            WebhookDelivery.objects.filter(pk=self.pk, status=self.status)
            .filter(next_attempt_at__lte=now)
            .update(status="sending", next_attempt_at=now)
        )
        if not claimed:
            return False
        self.refresh_from_db()
        return True

    def _tell_ticket(self, outcome):
        """Note on the ticket how an automation rule's webhook ended."""
        from apps.tickets.models import Ticket
        from apps.tickets.services import record_system_event

        ticket = Ticket.objects.filter(pk=self.ticket_id).first() if self.url else None
        if ticket:
            # The host only: the rest of the URL may hold a token.
            host = urlsplit(self.url).hostname
            record_system_event(ticket, None, f"Automation webhook to {host} {outcome}")

    def finish_success(self, answer=""):
        self.status = "sent"
        self.last_error = ""
        self.sent_at = timezone.now()
        self.next_attempt_at = self.sent_at
        self.save(update_fields=["status", "last_error", "sent_at", "next_attempt_at"])
        self._tell_ticket(f"returned {answer}")

    def schedule_retry_or_fail(self, error):
        """Count the failed attempt and either back off for another or give up."""
        self.attempts += 1
        self.last_error = (error or "")[:80]
        now = timezone.now()
        if self.attempts >= self.max_attempts:
            self.status = "failed"
            self.next_attempt_at = now
        else:
            self.status = "retry"
            self.next_attempt_at = _retry_in(self.attempts, now)
        self.save(update_fields=["status", "attempts", "last_error", "next_attempt_at"])
        if self.status == "failed":
            self._tell_ticket(f"failed: {self.last_error}")
