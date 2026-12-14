from django.core.mail import get_connection
from django.db import models
from django.utils import timezone


def _ticket_priority_choices():
    # Lazy import: choices resolve at check/migration form time, keeping
    # tickets off the inbox module-load import graph.
    from apps.tickets.models import Ticket

    return Ticket.PRIORITY_CHOICES


class Inbox(models.Model):
    name = models.CharField(max_length=120)
    email_address = models.EmailField(unique=True)
    is_default = models.BooleanField(default=False)
    active = models.BooleanField(default=True)

    # Routing defaults applied to tickets created from incoming email (#46.1).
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
    # SECURITY TODO: encrypt at rest (e.g. django-fernet-fields)
    smtp_password = models.CharField(max_length=255, blank=True, default="")
    smtp_use_tls = models.BooleanField(default=True)

    # Inbound (IMAP) — used in phase-04
    imap_host = models.CharField(max_length=255, blank=True, default="")
    imap_port = models.PositiveIntegerField(default=993)
    imap_username = models.CharField(max_length=255, blank=True, default="")
    imap_password = models.CharField(max_length=255, blank=True, default="")
    imap_use_ssl = models.BooleanField(default=True)
    imap_folder = models.CharField(max_length=120, default="INBOX")

    signature = models.TextField(blank=True, default="")
    last_polled_at = models.DateTimeField(null=True, blank=True)
    last_poll_status = models.CharField(max_length=255, blank=True, default="")
    last_seen_uid = models.PositiveIntegerField(default=0)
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
            )
        return get_connection()
