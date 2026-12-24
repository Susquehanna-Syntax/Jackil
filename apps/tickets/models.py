import secrets

from django.conf import settings
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

from apps.tenancy.managers import TenantManager
from apps.tenancy.models import OrganizationChild, default_organization_id


def new_reply_token():
    """An unguessable per-ticket token for email reply addresses.

    Lowercase hex because some mail systems fold the local part's case.
    64 bits: far too many to guess, short enough for an address.
    """
    return secrets.token_hex(8)


STATUS_VALUES = ["open", "in_progress", "pending", "awaiting_approval", "resolved", "closed"]
PRIORITY_VALUES = ["critical", "high", "medium", "low"]

#: Shown wherever a ticket names someone whose account has been deleted.
DELETED_USER_LABEL = "Deleted user"

#: Message kinds that only ever come from a named account, so an empty author
#: means the account is gone rather than "System" or an email sender.
ACCOUNT_BOUND_KINDS = ["reply", "note"]


def tag_names(text):
    """The tag names in comma-separated *text*: lowercase, each one once."""
    names = (part.strip().lower()[: Tag.MAX_LENGTH].strip() for part in str(text or "").split(","))
    return list(dict.fromkeys(name for name in names if name))


class Tag(models.Model):
    """A word tickets are grouped by. Always lowercase, so VPN and vpn are one."""

    MAX_LENGTH = 255

    name = models.CharField(max_length=MAX_LENGTH)

    class Meta:
        ordering = ["name"]  # noqa: RUF012
        constraints = [  # noqa: RUF012
            models.UniqueConstraint(Lower("name"), name="tag_name_unique_ci"),
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.name = self.name.strip().lower()
        super().save(*args, **kwargs)

    @classmethod
    def from_text(cls, text):
        """The tags named in comma-separated *text*, created if they are new."""
        return [cls.objects.get_or_create(name=name)[0] for name in tag_names(text)]


class Ticket(models.Model):
    PRIORITY_CHOICES = [
        ("critical", "Critical"),
        ("high", "High"),
        ("medium", "Medium"),
        ("low", "Low"),
    ]

    TYPE_CHOICES = [
        ("incident", "Incident"),
        ("request", "Request"),
        ("change", "Change"),
    ]

    STATUS_CHOICES = [
        ("open", "Open"),
        ("in_progress", "In Progress"),
        ("pending", "Pending"),
        ("awaiting_approval", "Awaiting approval"),
        ("resolved", "Resolved"),
        ("closed", "Closed"),
    ]

    # A ticket waits for approval by asking for it (approvals.py), not by hand.
    PICKABLE_STATUSES = [row for row in STATUS_CHOICES if row[0] != "awaiting_approval"]

    APPROVAL_MODES = [
        ("any", "One of them is enough"),
        ("all", "Everybody has to approve"),
    ]

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    title = models.CharField(max_length=255)
    description = models.TextField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="open")
    priority = models.CharField(max_length=20, choices=PRIORITY_CHOICES, default="medium")
    ticket_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default="incident")
    created_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_tickets",
    )
    logged_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="logged_tickets",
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
    watchers = models.ManyToManyField("accounts.User", blank=True, related_name="watched_tickets")
    department = models.ForeignKey(
        "accounts.Department", on_delete=models.SET_NULL, null=True, blank=True
    )
    tags = models.ManyToManyField(Tag, blank=True)
    SOURCE_CHOICES = [
        ("web", "Web"),
        ("email", "Email"),
        ("api", "API"),
        ("phone", "Phone"),
        ("walk_in", "Walk in"),
    ]
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default="web")
    approval_mode = models.CharField(max_length=3, choices=APPROVAL_MODES, default="any")
    requester_email = models.EmailField(blank=True, default="")
    # Who else gets the replies (#44); see recipients.py for the format.
    cc = models.TextField(blank=True, default="")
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
    # When the ticket entered its current status, set by save(). Timer rules
    # measure hours_in_status from it; updated_at moves with every edit.
    status_changed_at = models.DateTimeField(null=True, blank=True, editable=False)
    due_at = models.DateTimeField(null=True, blank=True)
    first_response_due = models.DateTimeField(null=True, blank=True)
    resolution_due = models.DateTimeField(null=True, blank=True)
    first_responded_at = models.DateTimeField(null=True, blank=True)
    response_breached = models.BooleanField(default=False)
    resolution_breached = models.BooleanField(default=False)
    # Somebody was told that the target is near (#48). Once for each.
    response_warned = models.BooleanField(default=False, editable=False)
    resolution_warned = models.BooleanField(default=False, editable=False)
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
    # Each organization counts for itself, so two may have a TKT-1.
    key = models.CharField(max_length=32, blank=True, editable=False)

    # Set through family.py, which refuses circles.
    parent = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="children"
    )
    # Where the conversation went on (merge.py). Always a ticket that is not
    # merged itself.
    merged_into = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="merged_from",
    )

    # Tenant scope (issue #16): .for_org() in views and widgets.
    objects = TenantManager()

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=STATUS_VALUES), name="ticket_status_valid"
            ),
            models.CheckConstraint(
                condition=models.Q(priority__in=PRIORITY_VALUES), name="ticket_priority_valid"
            ),
            models.UniqueConstraint(
                fields=["organization", "key"], name="uniq_ticket_organization_key"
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

            self.key = next_ticket_key(self.organization)
        # Every way a status changes (the status service, a reply reopening the
        # ticket, the API, the admin) passes through here.
        update_fields = kwargs.get("update_fields")
        writes_status = "status" in self.__dict__ and (
            update_fields is None or "status" in update_fields
        )
        if self._state.adding:
            if self.status_changed_at is None:
                self.status_changed_at = timezone.now()
        elif writes_status and self._loaded_status not in (None, self.status):
            self.status_changed_at = timezone.now()
            if update_fields is not None:
                kwargs["update_fields"] = {*update_fields, "status_changed_at"}
        super().save(*args, **kwargs)
        if writes_status:
            self._loaded_status = self.status

    # The status as the database last had it; None when it is not known.
    _loaded_status = None

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._loaded_status = instance.__dict__.get("status")
        return instance

    def refresh_from_db(self, using=None, fields=None, **kwargs):
        super().refresh_from_db(using=using, fields=fields, **kwargs)
        if fields is None or "status" in fields:
            self._loaded_status = self.__dict__.get("status")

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
    def status_options(self):
        """The statuses somebody can pick for it, with the one it has."""
        if self.merged_into_id:
            return [(self.status, self.get_status_display())]
        if self.status == "awaiting_approval":
            return self.STATUS_CHOICES
        return self.PICKABLE_STATUSES

    @property
    def tag_list(self):
        return [tag.name for tag in self.tags.all()] if self.pk else []

    @property
    def tag_text(self):
        """The tags as people type them: comma-separated."""
        return ", ".join(self.tag_list)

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
    """The sequence behind Ticket.key, one per organization and prefix it has
    used, row-locked on allocation."""

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.CASCADE, default=default_organization_id
    )
    prefix = models.CharField(max_length=10)
    next_number = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "prefix"], name="uniq_key_counter_organization_prefix"
            )
        ]

    def __str__(self):
        return self.prefix


class TicketMessage(OrganizationChild, models.Model):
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
    cc = models.TextField(blank=True, default="")
    # Shown to staff only.
    bcc = models.TextField(blank=True, default="")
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
        ("type", "Type"),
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


class Attachment(OrganizationChild, models.Model):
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


class Approval(models.Model):
    """One person's answer to whether a ticket may go ahead; see approvals.py."""

    STATUS_CHOICES = [
        ("pending", "Waiting"),
        ("approved", "Approved"),
        ("rejected", "Rejected"),
        ("cancelled", "No longer needed"),
    ]

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="approvals")
    approver = models.ForeignKey(
        "accounts.User", on_delete=models.SET_NULL, null=True, related_name="approvals"
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="pending")
    decided_at = models.DateTimeField(null=True, blank=True)
    comment = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["pk"]
        constraints = [
            models.UniqueConstraint(fields=["ticket", "approver"], name="uniq_approval_approver")
        ]

    def __str__(self):
        return f"{self.approver}: {self.get_status_display()}"


class TicketRating(OrganizationChild, models.Model):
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


class TicketPresence(models.Model):
    """Who has a ticket open right now (issue #52)."""

    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="presence")
    user = models.ForeignKey("accounts.User", on_delete=models.CASCADE, related_name="+")
    last_seen = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["ticket", "user"], name="uniq_ticket_presence")
        ]

    def __str__(self):
        return f"{self.user} on #{self.ticket_id}"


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

    objects = TenantManager()

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name
