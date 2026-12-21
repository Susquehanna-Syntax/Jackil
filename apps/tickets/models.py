import secrets

from django.conf import settings
from django.db import models
from django.utils import timezone

from apps.tenancy.models import default_organization_id


def new_reply_token():
    """An unguessable per-ticket token for email reply addresses.

    Lowercase hex because some mail systems fold the local part's case.
    64 bits: far too many to guess, short enough for an address.
    """
    return secrets.token_hex(8)


STATUS_VALUES = ["open", "in_progress", "pending", "resolved", "closed"]
PRIORITY_VALUES = ["critical", "high", "medium", "low"]

#: Shown wherever a ticket names someone whose account has been deleted.
DELETED_USER_LABEL = "Deleted user"

#: Message kinds that only ever come from a named account, so an empty author
#: means the account is gone rather than "System" or an email sender.
ACCOUNT_BOUND_KINDS = ["reply", "note"]


class Ticket(models.Model):
    PRIORITY_CHOICES = [
        ("critical", "Critical"),
        ("high", "High"),
        ("medium", "Medium"),
        ("low", "Low"),
    ]

    STATUS_CHOICES = [
        ("open", "Open"),
        ("in_progress", "In Progress"),
        ("pending", "Pending"),
        ("resolved", "Resolved"),
        ("closed", "Closed"),
    ]

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    title = models.CharField(max_length=255)
    description = models.TextField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="open")
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES, default="medium")
    created_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_tickets",
    )
    assigned_to = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assigned_tickets",
    )
    assigned_users = models.ManyToManyField(
        "accounts.User", blank=True, related_name="managed_tickets"
    )
    department = models.ForeignKey(
        "accounts.Department", on_delete=models.SET_NULL, null=True, blank=True
    )
    tags = models.TextField(blank=True, default="")
    SOURCE_CHOICES = [("web", "Web"), ("email", "Email"), ("api", "API")]
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default="web")
    requester_email = models.EmailField(blank=True, default="")
    # The inbox this ticket arrived on. Replies leave from it (falling back to
    # the default inbox when unset, e.g. for web/API tickets).
    inbox = models.ForeignKey(
        "inbox.Inbox",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tickets",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    due_at = models.DateTimeField(null=True, blank=True)
    first_response_due = models.DateTimeField(null=True, blank=True)
    resolution_due = models.DateTimeField(null=True, blank=True)
    first_responded_at = models.DateTimeField(null=True, blank=True)
    response_breached = models.BooleanField(default=False)
    resolution_breached = models.BooleanField(default=False)
    # SLA clock pausing (e.g. while Pending). sla_paused_at is set while the
    # clock is frozen; sla_paused_seconds accumulates the *working* seconds
    # banked across pause cycles, so due dates can be recomputed correctly
    # after a priority change.
    sla_paused_at = models.DateTimeField(null=True, blank=True)
    sla_paused_seconds = models.PositiveIntegerField(default=0)
    # Goes in the Reply-To address (support+t-<token>@...). Inbound mail is
    # threaded onto a ticket by this token, never by the guessable pk.
    reply_token = models.CharField(
        max_length=32, unique=True, editable=False, default=new_reply_token
    )
    # Readable customer-facing number (TKT-1042), separate from the pk. URLs
    # stay pk-based; people and email subjects see this. Allocated in save().
    key = models.CharField(max_length=32, unique=True, blank=True, editable=False)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=STATUS_VALUES), name="ticket_status_valid"
            ),
            models.CheckConstraint(
                condition=models.Q(priority__in=PRIORITY_VALUES), name="ticket_priority_valid"
            ),
        ]
        # Meta cannot read Ticket's class attributes, so the allowed values
        # are the module-level STATUS_VALUES / PRIORITY_VALUES. Keep them in
        # step with STATUS_CHOICES / PRIORITY_CHOICES (a test checks this).

    def __str__(self):
        return f"{self.title} ({self.display_key})"

    def save(self, *args, **kwargs):
        if not self.key:
            from .keys import next_ticket_key

            self.key = next_ticket_key()
        super().save(*args, **kwargs)

    @property
    def display_key(self):
        """What the UI and email print instead of the pk."""
        return self.key or f"#{self.pk}"

    def creator_display(self):
        """Creator's name, or a placeholder once the account is deleted."""
        if self.created_by_id is None:
            return DELETED_USER_LABEL
        return self.created_by.get_full_name() or self.created_by.username

    @property
    def tag_list(self):
        if self.tags:
            return [t.strip() for t in self.tags.split(",")]
        return []

    @property
    def progress(self):
        if self.status == "closed":
            return 100
        if self.status == "resolved":
            return 80
        if self.status == "pending":
            return 50
        if self.status == "in_progress":
            return 30
        return 10

    @property
    def color_class(self):
        colors = {"critical": "coral", "high": "rose", "medium": "lavender", "low": "mint"}
        return colors.get(self.priority, "lavender")


class TicketKeyCounter(models.Model):
    """Per-prefix sequence behind Ticket.key, row-locked on allocation."""

    prefix = models.CharField(max_length=10, primary_key=True)
    next_number = models.PositiveIntegerField(default=1)

    def __str__(self):
        return self.prefix


class TicketMessage(models.Model):
    KIND_CHOICES = [
        ("reply", "Reply"),  # public, visible to the customer
        ("note", "Internal note"),  # agents/admins only
        ("incoming_email", "Incoming email"),
        ("outgoing_email", "Outgoing email"),
        ("system", "System event"),  # audit trail (assigned, status change…)
    ]
    EMAIL_STATUS_CHOICES = [
        ("", "—"),
        ("queued", "Queued"),
        ("sent", "Sent"),
        ("failed", "Failed"),
    ]

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="messages")
    author = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ticket_messages",
    )
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default="reply")
    body = models.TextField(blank=True, default="")
    is_public = models.BooleanField(default=True)
    # Email metadata (blank for non-email messages)
    from_email = models.CharField(max_length=255, blank=True, default="")
    to_email = models.CharField(max_length=255, blank=True, default="")
    message_id = models.CharField(max_length=255, blank=True, default="", db_index=True)
    in_reply_to = models.CharField(max_length=255, blank=True, default="")
    email_status = models.CharField(
        max_length=10, choices=EMAIL_STATUS_CHOICES, blank=True, default=""
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.get_kind_display()} on #{self.ticket_id}"

    @property
    def is_email(self):
        return self.kind in ("incoming_email", "outgoing_email")

    @property
    def author_display(self):
        if self.author_id:
            return self.author.get_full_name() or self.author.username
        if self.from_email:
            return self.from_email
        return "System"


def attachment_upload_path(instance, filename):
    return f"attachments/ticket_{instance.ticket_id}/{filename}"


class TicketEvent(models.Model):
    """Structured change record for a ticket: who changed what, from and to.

    Written by ``record_event``; the human-readable timeline stays in
    TicketMessage (kind ``system``).
    """

    KIND_CHOICES = [
        ("status", "Status"),
        ("priority", "Priority"),
        ("assignee", "Assignee"),
        ("assignees", "Assignees"),
        ("due", "Due date"),
        ("sla", "SLA"),
        ("created", "Created"),
        ("automation", "Automation"),
    ]

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="events")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    field = models.CharField(max_length=30)
    old_value = models.CharField(max_length=255, blank=True, default="")
    new_value = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.kind} {self.field} on #{self.ticket_id}"


class Attachment(models.Model):
    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="attachments")
    message = models.ForeignKey(
        TicketMessage,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="attachments",
    )
    file = models.FileField(upload_to=attachment_upload_path)
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120, blank=True, default="")
    size = models.PositiveIntegerField(default=0)
    uploaded_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return self.original_name

    @property
    def size_display(self):
        n = self.size
        for unit in ("B", "KB", "MB", "GB"):
            if n < 1024 or unit == "GB":
                return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
            n /= 1024


class TicketRating(models.Model):
    """Customer satisfaction (CSAT) rating for a resolved ticket."""

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    ticket = models.OneToOneField(Ticket, on_delete=models.CASCADE, related_name="rating")
    score = models.PositiveSmallIntegerField()  # 1–5
    comment = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, blank=True
    )
    created_at = models.DateTimeField(default=timezone.now)

    def __str__(self):
        return f"{self.score}★ on #{self.ticket_id}"


class SavedView(models.Model):
    """A named, saved ticket-list filter set (an encoded querystring)."""

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    name = models.CharField(max_length=80)
    owner = models.ForeignKey("accounts.User", on_delete=models.CASCADE, related_name="saved_views")
    query = models.CharField(max_length=500, blank=True)
    is_shared = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name
