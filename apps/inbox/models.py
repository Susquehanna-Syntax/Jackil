from django.core.mail import get_connection
from django.db import models
from django.utils import timezone

from apps.tenancy.managers import TenantManager
from apps.tenancy.models import default_organization_id
from config.crypto import EncryptedCharField

from . import oauth

# Seconds before a mail server that stops answering is given up on; without it
# one hung connection would hold up every reply queued behind it.
SMTP_TIMEOUT = 30


# Encrypted tokens: Microsoft's grow with the account's group memberships.
TOKEN_LENGTH = 16384


def _ticket_priority_choices():
    # Lazy: the tickets app imports this module.
    from apps.tickets.models import Ticket

    return Ticket.PRIORITY_CHOICES


class Inbox(models.Model):
    AUTH_PASSWORD = "password"
    AUTH_OAUTH_MICROSOFT = oauth.MICROSOFT.key
    AUTH_OAUTH_GOOGLE = oauth.GOOGLE.key
    AUTH_METHOD_CHOICES = [
        (AUTH_PASSWORD, "Password (SMTP/IMAP)"),
        (AUTH_OAUTH_MICROSOFT, "Microsoft 365 (OAuth2)"),
        (AUTH_OAUTH_GOOGLE, "Gmail (OAuth2)"),
    ]

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    name = models.CharField(max_length=120)
    email_address = models.EmailField(unique=True)
    is_default = models.BooleanField(default=False)
    active = models.BooleanField(default=True)
    auth_method = models.CharField(
        max_length=20, choices=AUTH_METHOD_CHOICES, default=AUTH_PASSWORD
    )

    # Given to tickets opened by email to this inbox (#46).
    default_department = models.ForeignKey(
        "accounts.Department",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    default_priority = models.CharField(
        max_length=20, choices=_ticket_priority_choices, default="medium"
    )
    default_assignee = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        limit_choices_to={"role__in": ["admin", "agent"]},
    )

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

    # Microsoft 365 and Gmail (#46): the account that signed in, its refresh token,
    # and one access token per service, because Microsoft issues them separately.
    # Gmail needs only the first.
    oauth_account = models.EmailField(blank=True, default="")
    oauth_refresh_token = EncryptedCharField(max_length=TOKEN_LENGTH, blank=True, default="")
    oauth_imap_token = EncryptedCharField(max_length=TOKEN_LENGTH, blank=True, default="")
    oauth_imap_expires_at = models.DateTimeField(null=True, blank=True)
    oauth_graph_token = EncryptedCharField(max_length=TOKEN_LENGTH, blank=True, default="")
    oauth_graph_expires_at = models.DateTimeField(null=True, blank=True)

    signature = models.TextField(blank=True, default="")
    last_polled_at = models.DateTimeField(null=True, blank=True)
    last_poll_status = models.CharField(max_length=255, blank=True, default="")
    last_seen_uid = models.PositiveIntegerField(default=0)
    # Held by the poller working this inbox, so overlapping cron runs never
    # walk the same mailbox. Expires after MAIL_POLL_LOCK_SECONDS.
    poll_lock = models.CharField(max_length=32, blank=True, default="")
    poll_locked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    objects = TenantManager()

    class Meta:
        verbose_name_plural = "inboxes"
        ordering = ["-is_default", "name"]

    def __str__(self):
        return f"{self.name} <{self.email_address}>"

    @property
    def oauth_provider(self):
        """Where this inbox signs in with a token; None when it uses a password."""
        return oauth.PROVIDERS.get(self.auth_method)

    @property
    def uses_microsoft(self):
        return self.auth_method == self.AUTH_OAUTH_MICROSOFT

    @property
    def uses_google(self):
        return self.auth_method == self.AUTH_OAUTH_GOOGLE

    @property
    def mailbox(self):
        """The mailbox to open: a shared one differs from the account that signed in."""
        return self.imap_username or self.email_address

    @classmethod
    def get_default(cls, organization):
        """The inbox *organization* sends from when nothing else names one."""
        own = cls.objects.for_org(organization)
        return own.filter(active=True).order_by("-is_default", "id").first()

    def reply_to_address(self, ticket):
        """Plus-addressed reply token: support+t-<reply_token>@domain."""
        local, _, domain = self.email_address.partition("@")
        return f"{local}+t-{ticket.reply_token}@{domain}"

    def get_connection(self):
        """SMTP connection for this inbox, or the default backend (console in
        dev) when no SMTP host is configured."""
        if self.uses_google:
            return get_connection(
                backend="apps.inbox.gmail.GmailBackend",
                username=self.mailbox,
                password=oauth.access_token(self, oauth.IMAP),
                timeout=SMTP_TIMEOUT,
            )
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
    cc = models.JSONField(default=list, blank=True)
    bcc = models.JSONField(default=list, blank=True)
    subject = models.CharField(max_length=255)
    body = models.TextField()
    headers = models.JSONField(default=dict)
    html_body = models.TextField(blank=True, default="")
    # [[file name, text or base64:-prefixed content, MIME type]]; emptied once sent.
    attachments = models.JSONField(default=list, blank=True)
    #: Holds a link that lets its reader act: the text goes when the email has.
    private = models.BooleanField(default=False)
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
