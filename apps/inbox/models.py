from django.core.mail import get_connection
from django.db import models
from django.utils import timezone

from apps.tenancy.models import default_organization_id
from config.crypto import EncryptedCharField

# Seconds before a mail server that stops answering is given up on; without it
# one hung connection would hold up every reply queued behind it.
SMTP_TIMEOUT = 30


class Inbox(models.Model):
    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    name = models.CharField(max_length=120)
    email_address = models.EmailField(unique=True)
    is_default = models.BooleanField(default=False)
    active = models.BooleanField(default=True)

    # Outbound (SMTP)
    smtp_host = models.CharField(max_length=255, blank=True, default="")
    smtp_port = models.PositiveIntegerField(default=587)
    smtp_username = models.CharField(max_length=255, blank=True, default="")
    smtp_password = EncryptedCharField(max_length=512, blank=True, default="")
    smtp_use_tls = models.BooleanField(default=True)

    # Inbound (IMAP) — used in phase-04
    imap_host = models.CharField(max_length=255, blank=True, default="")
    imap_port = models.PositiveIntegerField(default=993)
    imap_username = models.CharField(max_length=255, blank=True, default="")
    imap_password = EncryptedCharField(max_length=512, blank=True, default="")
    imap_use_ssl = models.BooleanField(default=True)
    imap_folder = models.CharField(max_length=120, default="INBOX")

    signature = models.TextField(blank=True, default="")
    last_polled_at = models.DateTimeField(null=True, blank=True)
    last_poll_status = models.CharField(max_length=255, blank=True, default="")
    last_seen_uid = models.PositiveIntegerField(default=0)
    # Held by the poller working this inbox, so overlapping cron runs never
    # walk the same mailbox. Expires after MAIL_POLL_LOCK_SECONDS.
    poll_lock = models.CharField(max_length=32, blank=True, default="")
    poll_locked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name_plural = "inboxes"
        ordering = ["-is_default", "name"]

    def __str__(self):
        return f"{self.name} <{self.email_address}>"

    @classmethod
    def get_default(cls):
        return cls.objects.filter(active=True).order_by("-is_default", "id").first()

    def reply_to_address(self, ticket):
        """Plus-addressed reply token: support+t-<reply_token>@domain."""
        local, _, domain = self.email_address.partition("@")
        return f"{local}+t-{ticket.reply_token}@{domain}"

    def get_connection(self):
        """SMTP connection for this inbox, or the default backend (console in
        dev) when no SMTP host is configured."""
        if self.smtp_host:
            return get_connection(
                backend="django.core.mail.backends.smtp.EmailBackend",
                host=self.smtp_host,
                port=self.smtp_port,
                username=self.smtp_username,
                password=self.smtp_password,
                use_tls=self.smtp_use_tls,
                timeout=SMTP_TIMEOUT,
            )
        return get_connection()

    def try_lock(self, token):
        """Claim this inbox for one poll: True if it was free or the holder's
        claim has expired."""
        from datetime import timedelta

        from django.conf import settings
        from django.db.models import Q

        stale = timezone.now() - timedelta(seconds=settings.MAIL_POLL_LOCK_SECONDS)
        return bool(
            Inbox.objects.filter(pk=self.pk)
            .filter(Q(poll_lock="") | Q(poll_locked_at__lt=stale) | Q(poll_locked_at=None))
            .update(poll_lock=token, poll_locked_at=timezone.now())
        )

    def release_lock(self, token):
        """Drop our claim, never one another poller has taken since."""
        Inbox.objects.filter(pk=self.pk, poll_lock=token).update(poll_lock="", poll_locked_at=None)


class InboundFailure(models.Model):
    """A message poll_inbox could not import, keyed by a hash of its bytes, so
    each message has its own attempt count."""

    inbox = models.ForeignKey(Inbox, on_delete=models.CASCADE, related_name="failures")
    digest = models.CharField(max_length=64)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    first_failed_at = models.DateTimeField(default=timezone.now)
    last_failed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["inbox", "digest"], name="inbox_failure_unique_digest")
        ]

    def __str__(self):
        return f"{self.inbox_id}:{self.digest[:12]} ×{self.attempts}"


class OutboundEmail(models.Model):
    """Outgoing email waiting for SMTP. Rows are enqueued inside the request
    and delivered by the process_outbox command, so a slow relay never blocks
    a reply POST."""

    STATUS_CHOICES = [
        ("queued", "Queued"),
        ("sent", "Sent"),
        ("failed", "Failed"),
        ("dead", "Dead"),
    ]

    message = models.ForeignKey(
        "tickets.TicketMessage",
        on_delete=models.CASCADE,
        null=True,
        related_name="outbound",
    )
    inbox = models.ForeignKey(Inbox, on_delete=models.SET_NULL, null=True)
    to_addr = models.EmailField()
    subject = models.CharField(max_length=255)
    body = models.TextField()
    headers = models.JSONField(default=dict)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="queued")
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True)
    last_error = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["status", "next_attempt_at"])]

    def __str__(self):
        return f"{self.subject} -> {self.to_addr} ({self.status})"
