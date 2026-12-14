import secrets

from django.db import models
from django.utils import timezone


def new_reply_token():
    """An unguessable per-ticket token for email reply addresses.

    Lowercase hex because some mail systems fold the local part's case.
    64 bits: far too many to guess, short enough for an address.
    """
    return secrets.token_hex(8)


STATUS_VALUES = ["open", "in_progress", "pending", "resolved", "closed"]
PRIORITY_VALUES = ["critical", "high", "medium", "low"]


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

    title = models.CharField(max_length=255)
    description = models.TextField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="open")
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES, default="medium")
    created_by = models.ForeignKey(
        "accounts.User", on_delete=models.CASCADE, related_name="created_tickets"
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
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    # When the ticket entered its current status; time-based automation
    # measures hours_in_status from this, not from updated_at (any edit
    # touches updated_at).
    status_changed_at = models.DateTimeField(null=True, blank=True)
    due_at = models.DateTimeField(null=True, blank=True)
    first_response_due = models.DateTimeField(null=True, blank=True)
    resolution_due = models.DateTimeField(null=True, blank=True)
    first_responded_at = models.DateTimeField(null=True, blank=True)
    response_breached = models.BooleanField(default=False)
    resolution_breached = models.BooleanField(default=False)
    # SLA clock pausing (e.g. while Pending). sla_paused_at is set while the
    # clock is frozen; sla_paused_seconds accumulates across pause cycles so
    # due dates can be recomputed correctly after a priority change.
    sla_paused_at = models.DateTimeField(null=True, blank=True)
    sla_paused_seconds = models.PositiveIntegerField(default=0)
    # Goes in the Reply-To address (support+t-<token>@...). Inbound mail is
    # threaded onto a ticket by this token, never by the guessable pk.
    reply_token = models.CharField(
        max_length=32, unique=True, editable=False, default=new_reply_token
    )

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
        return f"{self.title} (#{self.pk})"

    def save(self, *args, **kwargs):
        # Every way a status changes (the status service, automation, a reply
        # reopening the ticket, the API) passes through here, so hours in
        # status is measured from the real change, and a new ticket starts
        # its clock at creation unless a value was given explicitly.
        update_fields = kwargs.get("update_fields")
        writes_status = update_fields is None or "status" in update_fields
        if self._state.adding:
            if self.status_changed_at is None:
                self.status_changed_at = timezone.now()
        elif writes_status and self.status != getattr(self, "_loaded_status", self.status):
            self.status_changed_at = timezone.now()
            if update_fields is not None:
                kwargs["update_fields"] = {*update_fields, "status_changed_at"}
        super().save(*args, **kwargs)
        if writes_status:
            self._loaded_status = self.status

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._loaded_status = instance.__dict__.get("status")
        return instance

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
        if self.author:
            return self.author.get_full_name() or self.author.username
        if self.from_email:
            return self.from_email
        return "System"


def attachment_upload_path(instance, filename):
    return f"attachments/ticket_{instance.ticket_id}/{filename}"


class Attachment(models.Model):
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

    name = models.CharField(max_length=80)
    owner = models.ForeignKey("accounts.User", on_delete=models.CASCADE, related_name="saved_views")
    query = models.CharField(max_length=500, blank=True)
    is_shared = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name
