"""What a consulting business keeps about its clients.

A client company is an ``Organization`` and a contact is a customer in it; these
rows only add to them. Either may have no row yet: ``of()`` then answers with an
unsaved one.
"""

import uuid
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.utils import timezone

from apps.tenancy.managers import TenantManager, TenantQuerySet
from config.crypto import EncryptedCharField

from .numbers import cents


class CompanyProfile(models.Model):
    STATUS_CHOICES = [
        ("lead", "Lead"),
        ("prospect", "Prospect"),
        ("client", "Client"),
        ("former", "Former client"),
    ]

    organization = models.OneToOneField(
        "tenancy.Organization", on_delete=models.CASCADE, related_name="crm"
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="lead")
    industry = models.CharField(max_length=100, blank=True, default="")
    website = models.URLField(blank=True, default="")
    phone = models.CharField(max_length=40, blank=True, default="")
    billing_email = models.EmailField(blank=True, default="")
    address = models.CharField("street address", max_length=300, blank=True, default="")
    city = models.CharField(max_length=100, blank=True, default="")
    region = models.CharField("state or region", max_length=100, blank=True, default="")
    postal_code = models.CharField(max_length=20, blank=True, default="")
    country = models.CharField(max_length=100, blank=True, default="")
    tax_id = models.CharField("tax ID", max_length=50, blank=True, default="")
    account_owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crm_companies",
    )
    payment_terms_days = models.PositiveSmallIntegerField(
        "payment terms (days)", default=30, validators=[MaxValueValidator(365)]
    )
    hourly_rate = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
        help_text="Leave empty to use your usual rates.",
    )
    notes = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    def __str__(self):
        return f"{self.organization} ({self.get_status_display()})"

    @classmethod
    def of(cls, organization):
        """An organization from before the CRM is a client already."""
        return cls.objects.filter(organization=organization).first() or cls(
            organization=organization, status="client"
        )


class ContactQuerySet(TenantQuerySet):
    organization_path = "user__organization"


class ContactProfile(models.Model):
    """More about a customer. Their name, email and phone are on the user."""

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="crm_contact"
    )
    job_title = models.CharField(max_length=120, blank=True, default="")
    mobile = models.CharField(max_length=40, blank=True, default="")
    primary = models.BooleanField("primary contact", default=False)
    billing_contact = models.BooleanField(default=False)
    marketing_opt_in = models.BooleanField("agreed to marketing email", default=False)
    notes = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        editable=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = models.Manager.from_queryset(ContactQuerySet)()

    def __str__(self):
        return str(self.user)

    def clean(self):
        super().clean()
        # A new contact's user is there before it has an id.
        if not self.primary or not ContactProfile.user.is_cached(self) and not self.user_id:
            return
        others = ContactProfile.objects.for_org(self.user.organization).filter(primary=True)
        other = others.exclude(user=self.user_id).select_related("user").first()
        if other is not None:
            name = other.user.get_full_name() or other.user.email
            raise ValidationError({"primary": f"{name} is the primary contact already."})

    @classmethod
    def of(cls, user):
        return cls.objects.filter(user=user).first() or cls(user=user)


class Activity(models.Model):
    """Something done with a company, or a follow-up still to do."""

    TASK = "task"
    LOG_KINDS = [
        ("call", "Call"),
        ("meeting", "Meeting"),
        ("email", "Email"),
        ("note", "Note"),
    ]
    KIND_CHOICES = [*LOG_KINDS, (TASK, "Follow-up")]

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.CASCADE, related_name="crm_activities"
    )
    contact = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crm_activities",
    )
    kind = models.CharField(max_length=10, choices=KIND_CHOICES)
    subject = models.CharField(max_length=200)
    body = models.TextField("details", blank=True, default="")
    deal = models.ForeignKey(
        "crm.Deal", on_delete=models.SET_NULL, null=True, blank=True, related_name="activities"
    )
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="crm_tasks",
    )
    due_at = models.DateTimeField("due", null=True)
    #: When it happened. Empty only for a follow-up that is still open.
    done_at = models.DateTimeField("when", null=True)
    reminded_at = models.DateTimeField(null=True, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        editable=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    class Meta:
        ordering = ["-done_at", "-pk"]
        verbose_name_plural = "activities"
        indexes = [
            models.Index(fields=["organization", "done_at"]),
            models.Index(fields=["done_at", "due_at"]),
        ]

    def __str__(self):
        return self.subject

    @property
    def is_task(self):
        return self.kind == self.TASK

    @property
    def overdue(self):
        return self.done_at is None and self.due_at is not None and self.due_at < timezone.now()


class Pipeline(models.Model):
    """The stages a sale goes through. Shared by every company."""

    name = models.CharField(max_length=100, unique=True)
    is_default = models.BooleanField("the default", default=False)

    class Meta:
        ordering = ["-is_default", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["is_default"],
                condition=models.Q(is_default=True),
                name="uniq_default_crm_pipeline",
            )
        ]

    def __str__(self):
        return self.name


class Stage(models.Model):
    OPEN, WON, LOST = "open", "won", "lost"
    KIND_CHOICES = [(OPEN, "Open"), (WON, "Won"), (LOST, "Lost")]

    pipeline = models.ForeignKey(Pipeline, on_delete=models.CASCADE, related_name="stages")
    name = models.CharField(max_length=60)
    order = models.PositiveSmallIntegerField(default=0)
    probability = models.PositiveSmallIntegerField(
        "chance of winning (%)", default=0, validators=[MaxValueValidator(100)]
    )
    kind = models.CharField(max_length=4, choices=KIND_CHOICES, default=OPEN)

    class Meta:
        ordering = ["pipeline", "order", "pk"]

    def __str__(self):
        return self.name


class Deal(models.Model):
    """Work a company may buy. Its stage changes only through ``deals.move``."""

    SOURCE_CHOICES = [
        ("referral", "Referral"),
        ("website", "Website"),
        ("inbound", "Inbound email"),
        ("outbound", "Outbound"),
        ("partner", "Partner"),
        ("other", "Other"),
    ]
    AMOUNT = {
        "max_digits": 12,
        "decimal_places": 2,
        "default": 0,
        "validators": [MinValueValidator(0)],
    }

    organization = models.ForeignKey(
        "tenancy.Organization",
        on_delete=models.CASCADE,
        related_name="crm_deals",
        verbose_name="company",
    )
    contact = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crm_deals",
    )
    title = models.CharField(max_length=200)
    stage = models.ForeignKey(Stage, on_delete=models.PROTECT, related_name="deals")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crm_owned_deals",
    )
    amount_one_time = models.DecimalField("one-time amount", **AMOUNT)
    amount_monthly = models.DecimalField("monthly amount", **AMOUNT)
    expected_close = models.DateField(null=True, blank=True)
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES, default="other")
    notes = models.TextField(blank=True, default="")
    lost_reason = models.CharField("why it was lost", max_length=300, blank=True, default="")
    closed_at = models.DateTimeField(null=True, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        editable=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    class Meta:
        ordering = [models.F("expected_close").asc(nulls_last=True), "pk"]
        indexes = [models.Index(fields=["organization", "stage"])]

    def __str__(self):
        return self.title


class DealEventQuerySet(TenantQuerySet):
    organization_path = "deal__organization"


class DealEvent(models.Model):
    """One move of a deal. The names are kept as they were then."""

    deal = models.ForeignKey(Deal, on_delete=models.CASCADE, related_name="events")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    #: Empty for the stage it started in.
    from_stage = models.CharField(max_length=60, blank=True, default="")
    to_stage = models.CharField(max_length=60)
    created_at = models.DateTimeField(default=timezone.now)

    objects = models.Manager.from_queryset(DealEventQuerySet)()

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return f"{self.deal}: {self.from_stage} → {self.to_stage}"


def days_list(text):
    """The numbers in "3, 10, 30"."""
    parts = [part.strip() for part in text.split(",") if part.strip()]
    if not all(part.isdecimal() and 1 <= int(part) <= 365 for part in parts):
        raise ValidationError("Write days from 1 to 365 with commas between them.")
    return sorted({int(part) for part in parts})


class CrmSettings(models.Model):
    """The consultancy itself, as its quotes and invoices show it. Singleton (pk=1)."""

    name = models.CharField("your company's name", max_length=150, blank=True, default="")
    address = models.TextField(blank=True, default="")
    email = models.EmailField(blank=True, default="")
    phone = models.CharField(max_length=40, blank=True, default="")
    tax_id = models.CharField("tax ID", max_length=50, blank=True, default="")
    #: A PNG made here from what was uploaded, so it is served and drawn as it is.
    logo = models.BinaryField(default=bytes, blank=True)
    default_terms = models.TextField(
        "terms on a new quote", blank=True, default="", max_length=20000
    )
    payment_terms_days = models.PositiveSmallIntegerField(
        "payment terms of a new company (days)", default=30, validators=[MaxValueValidator(365)]
    )
    quote_valid_days = models.PositiveSmallIntegerField(
        "days a new quote is valid", default=30, validators=[MaxValueValidator(365)]
    )
    payment_details = models.TextField(
        "how to pay, on every invoice", blank=True, default="", max_length=5000
    )
    reminder_days = models.CharField(
        "remind of an unpaid invoice after (days)",
        max_length=60,
        blank=True,
        default="3, 10, 30",
        validators=[days_list],
        help_text="Days past the due date, with commas. Empty: no reminders.",
    )
    bill_time_from = models.DateField(
        "bill time worked from",
        default=timezone.localdate,
        help_text="Time before this day never gets on an invoice.",
    )

    # Only together: without the second one nobody would hear of a payment.
    stripe_secret_key = EncryptedCharField(max_length=1024, blank=True, default="", editable=False)
    stripe_webhook_secret = EncryptedCharField(
        max_length=1024, blank=True, default="", editable=False
    )

    class Meta:
        verbose_name = verbose_name_plural = "CRM settings"

    def __str__(self):
        return self.name or "CRM settings"

    @classmethod
    def get_solo(cls):
        return cls.objects.get_or_create(pk=1)[0]


def _percent(**options):
    limits = [MinValueValidator(0), MaxValueValidator(100)]
    return models.DecimalField(max_digits=6, decimal_places=3, validators=limits, **options)


def _price(**options):
    return models.DecimalField(
        max_digits=12, decimal_places=2, validators=[MinValueValidator(0)], **options
    )


class TaxRate(models.Model):
    name = models.CharField(max_length=60, unique=True)
    percent = _percent()
    is_default = models.BooleanField("use it for new lines", default=False)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.percent.normalize():f}%)"

    def save(self, *args, **kwargs):
        with transaction.atomic():
            super().save(*args, **kwargs)
            if self.is_default:
                TaxRate.objects.exclude(pk=self.pk).update(is_default=False)

    @classmethod
    def default_percent(cls):
        rate = cls.objects.filter(is_default=True).first()
        return rate.percent if rate else 0


class CatalogItem(models.Model):
    """Something sold often enough to pick it from a list."""

    MONTHLY = "monthly"
    KIND_CHOICES = [
        ("hours", "Hours of work"),
        ("fixed", "Fixed-price service"),
        ("product", "Product"),
        (MONTHLY, "Monthly service"),
    ]

    name = models.CharField(max_length=150, unique=True)
    description = models.TextField(blank=True, default="", max_length=1000)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default="hours")
    unit_price = _price()
    tax_rate = models.ForeignKey(TaxRate, on_delete=models.SET_NULL, null=True, blank=True)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Sequence(models.Model):
    """The last number given out for one kind of document. See ``numbers.take``."""

    name = models.CharField(max_length=30, unique=True)
    last = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f"{self.name}: {self.last}"


class Quote(models.Model):
    """An offer to a company. Only a draft changes: a new version replaces one
    that was sent, under the same number."""

    DRAFT, SENT, ACCEPTED, DECLINED, EXPIRED = "draft", "sent", "accepted", "declined", "expired"
    STATUS_CHOICES = [
        (DRAFT, "Draft"),
        (SENT, "Sent"),
        (ACCEPTED, "Accepted"),
        (DECLINED, "Declined"),
        (EXPIRED, "Expired"),
    ]
    TOTAL = {"max_digits": 14, "decimal_places": 2, "default": 0, "editable": False}

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, related_name="crm_quotes"
    )
    number = models.CharField(max_length=20, editable=False)
    version = models.PositiveSmallIntegerField(default=1, editable=False)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=DRAFT, editable=False)
    title = models.CharField(max_length=200)
    contact = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crm_quotes",
    )
    deal = models.ForeignKey(
        Deal, on_delete=models.SET_NULL, null=True, blank=True, related_name="quotes"
    )
    intro = models.TextField("introduction", blank=True, default="", max_length=20000)
    terms = models.TextField(blank=True, default="", max_length=20000)
    valid_until = models.DateField()
    # Kept from the last save, and never from a browser.
    subtotal_one_time = models.DecimalField(**TOTAL)
    tax_one_time = models.DecimalField(**TOTAL)
    subtotal_monthly = models.DecimalField(**TOTAL)
    tax_monthly = models.DecimalField(**TOTAL)
    sent_at = models.DateTimeField(null=True, editable=False)
    #: SHA-256 of the token in the link the client was sent. The link itself is
    #: kept nowhere: sending again makes a new one and ends the old one.
    token_hash = models.CharField(max_length=64, null=True, blank=True, unique=True, editable=False)
    starts_project = models.BooleanField("start a project when it is accepted", default=False)
    project = models.OneToOneField(
        "projects.Project",
        on_delete=models.SET_NULL,
        null=True,
        editable=False,
        related_name="crm_quote",
    )
    #: What the client was sent, byte for byte. Empty while it is a draft.
    pdf = models.BinaryField(default=bytes, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        editable=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    class Meta:
        ordering = ["-created_at", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["number", "version"], name="uniq_crm_quote_version")
        ]

    def __str__(self):
        return self.name

    @property
    def name(self):
        return self.number if self.version == 1 else f"{self.number} v{self.version}"

    @property
    def file_name(self):
        return f"{self.name.replace(' ', '-')}.pdf"

    @property
    def total_one_time(self):
        return self.subtotal_one_time + self.tax_one_time

    @property
    def total_monthly(self):
        return self.subtotal_monthly + self.tax_monthly


class Line(models.Model):
    """One thing on a document, and what it costs."""

    order = models.PositiveSmallIntegerField(default=0, editable=False)
    description = models.TextField(max_length=1000)
    quantity = models.DecimalField(
        max_digits=10, decimal_places=2, default=1, validators=[MinValueValidator(Decimal("0.01"))]
    )
    unit_price = _price()
    discount = _percent(default=0)
    tax_rate = _percent(default=0)

    class Meta:
        abstract = True
        ordering = ["order", "pk"]

    def __str__(self):
        return self.description[:60]

    @property
    def net(self):
        """What the line costs before tax, rounded once."""
        return cents(self.quantity * self.unit_price * (100 - self.discount) / 100)

    @property
    def tax(self):
        return cents(self.net * self.tax_rate / 100)


class QuoteLine(Line):
    quote = models.ForeignKey(Quote, on_delete=models.CASCADE, related_name="lines")
    catalog_item = models.ForeignKey(
        CatalogItem, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    recurring = models.BooleanField("every month", default=False)


class QuoteAnswer(models.Model):
    """The client's decision, and what they had before them when they made it."""

    quote = models.OneToOneField(Quote, on_delete=models.PROTECT, related_name="answer")
    accepted = models.BooleanField()
    name = models.CharField(max_length=150)
    reason = models.CharField(max_length=500, blank=True, default="")
    pdf_sha256 = models.CharField(max_length=64)
    ip = models.GenericIPAddressField(null=True)
    user_agent = models.CharField(max_length=300, blank=True, default="")
    #: Who was signed in, if anybody: the client, or staff writing down what the
    #: client told them.
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    by_staff = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.quote}: {'accepted' if self.accepted else 'declined'} by {self.name}"


class Contract(models.Model):
    """Work agreed for longer: hours every month, a block of hours, a fixed fee or
    services billed every month. What was used of it is worked out from the time
    entries, see contracts.py."""

    RETAINER, BLOCK, FIXED, RECURRING = "retainer", "block", "fixed", "recurring"
    KIND_CHOICES = [
        (RETAINER, "Retainer: hours every month"),
        (BLOCK, "Block of hours"),
        (FIXED, "Fixed monthly fee"),
        (RECURRING, "Recurring services"),
    ]
    #: The kinds that time counts against.
    HOURS = (RETAINER, BLOCK)
    DRAFT, ACTIVE, ENDED, CANCELLED = "draft", "active", "ended", "cancelled"
    STATUS_CHOICES = [
        (DRAFT, "Draft"),
        (ACTIVE, "Active"),
        (ENDED, "Ended"),
        (CANCELLED, "Cancelled"),
    ]

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, related_name="crm_contracts"
    )
    number = models.CharField(max_length=20, unique=True, editable=False)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=DRAFT, editable=False)
    title = models.CharField(max_length=200)
    kind = models.CharField(max_length=10, choices=KIND_CHOICES, default=RETAINER)
    start = models.DateField()
    end = models.DateField("last day", null=True, blank=True, help_text="Empty: until cancelled.")
    renews_for = models.PositiveSmallIntegerField(
        "renews for (months)",
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(120)],
        help_text="Empty: it ends on its last day.",
    )
    notice_days = models.PositiveSmallIntegerField(
        "notice (days)", default=0, validators=[MaxValueValidator(365)]
    )
    monthly_fee = _price(default=0)
    included_hours = models.DecimalField(
        "hours a month",
        max_digits=7,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    rollover_unused = models.BooleanField(
        "hours left over can be used in the next month", default=False
    )
    block_hours = models.DecimalField(
        "hours in the block",
        max_digits=8,
        decimal_places=2,
        default=0,
        validators=[MinValueValidator(0)],
    )
    hourly_rate = _price(default=0, help_text="For a block, and for hours beyond the agreed ones.")
    billing_day = models.PositiveSmallIntegerField(
        "billed on day",
        default=1,
        validators=[MinValueValidator(1), MaxValueValidator(28)],
        help_text="Of every month, 1 to 28.",
    )
    sla_policy = models.ForeignKey(
        "sla.SLAPolicy",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        verbose_name="SLA policy",
    )
    quote = models.ForeignKey(
        Quote, on_delete=models.SET_NULL, null=True, editable=False, related_name="contracts"
    )
    activated_at = models.DateTimeField(null=True, editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        editable=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return self.number

    @property
    def counts_hours(self):
        return self.kind in self.HOURS

    @property
    def last_notice(self):
        """The last day to say it should not go on. None: there is no last day."""
        return self.end and self.end - timedelta(days=self.notice_days)

    @property
    def is_expiring(self):
        soon = timezone.localdate() + timedelta(days=30)
        return self.status == self.ACTIVE and self.end is not None and self.last_notice <= soon


class ContractLine(Line):
    """A service billed every month."""

    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, related_name="lines")


class ContractAlert(models.Model):
    """Something staff were told, so that they are told once."""

    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, related_name="alerts")
    kind = models.CharField(max_length=10)
    #: The first day of the month or the block it was about, or the last day of the contract.
    period = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["contract", "kind", "period"], name="uniq_crm_contract_alert"
            )
        ]

    def __str__(self):
        return f"{self.contract}: {self.kind} ({self.period})"


class Invoice(models.Model):
    """What a company owes. A draft changes and has no number; the number comes
    with sending it, and from then on it stays as it is. A credit note is an
    invoice that takes away from another one."""

    DRAFT, SENT, PAID, VOID = "draft", "sent", "paid", "void"
    STATUS_CHOICES = [(DRAFT, "Draft"), (SENT, "Sent"), (PAID, "Paid"), (VOID, "Void")]
    TOTAL = {"max_digits": 14, "decimal_places": 2, "default": 0, "editable": False}

    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, related_name="crm_invoices"
    )
    number = models.CharField(max_length=20, unique=True, null=True, editable=False)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=DRAFT, editable=False)
    credit_of = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, editable=False, related_name="credits"
    )
    contact = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="crm_invoices",
    )
    terms_days = models.PositiveSmallIntegerField(
        "to be paid within (days)", default=30, validators=[MaxValueValidator(365)]
    )
    notes = models.TextField(blank=True, default="", max_length=20000)
    issue_date = models.DateField(null=True, editable=False)
    due_date = models.DateField(null=True, editable=False)
    # Kept from the last save, and never from a browser.
    subtotal = models.DecimalField(**TOTAL)
    tax = models.DecimalField(**TOTAL)
    #: The sum of its payments and credits.
    settled = models.DecimalField(**TOTAL)
    sent_at = models.DateTimeField(null=True, editable=False)
    void_reason = models.CharField(max_length=300, blank=True, default="", editable=False)
    #: What the client was sent, byte for byte. Empty while it is a draft.
    pdf = models.BinaryField(default=bytes, editable=False)
    #: Empty for a draft that was made by itself.
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        editable=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    class Meta:
        ordering = ["-created_at", "-pk"]

    def __str__(self):
        return self.name

    @property
    def name(self):
        return self.number or f"Draft {self.pk}"

    @property
    def file_name(self):
        return f"{self.name.replace(' ', '-')}.pdf"

    @property
    def total(self):
        return self.subtotal + self.tax

    @property
    def balance(self):
        """What is still to be paid. Below zero: what we owe them."""
        return self.total - self.settled

    @property
    def refund(self):
        return max(-self.balance, Decimal(0))

    @property
    def days_late(self):
        if self.status != self.SENT:
            return 0
        return max((timezone.localdate() - self.due_date).days, 0)

    @property
    def state(self):
        """The status, or what matters more than that."""
        if self.credit_of_id and self.status == self.PAID:
            return "credited"
        if self.days_late:
            return "overdue"
        if self.status == self.SENT and self.settled:
            return "partial"
        return self.status

    @property
    def state_name(self):
        names = {"credited": "Credit note", "overdue": "Overdue", "partial": "Partly paid"}
        return names.get(self.state) or self.get_status_display()


class InvoiceLine(Line):
    """One amount, and where it came from. What it came from is billed for as long
    as the line exists: a line taken off a draft gives it back."""

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="lines")
    quote_line = models.OneToOneField(
        QuoteLine, on_delete=models.PROTECT, null=True, editable=False, related_name="invoiced"
    )
    contract = models.ForeignKey(
        Contract, on_delete=models.SET_NULL, null=True, editable=False, related_name="+"
    )


class BilledTime(models.Model):
    """A time entry that is dealt with: on a line of an invoice, or among the
    hours of a contract. One row per entry, so it cannot be billed twice."""

    entry = models.OneToOneField(
        "timetracking.TimeEntry", on_delete=models.CASCADE, related_name="crm_billed"
    )
    line = models.ForeignKey(
        InvoiceLine, on_delete=models.CASCADE, null=True, related_name="billed_time"
    )
    contract = models.ForeignKey(
        Contract, on_delete=models.CASCADE, null=True, related_name="billed_time"
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(line=None) ^ models.Q(contract=None),
                name="crm_billed_time_has_one_reason",
            )
        ]

    def __str__(self):
        return f"time entry {self.entry_id}"


class ContractMonth(models.Model):
    """A month whose fee and services are on an invoice. It stays when somebody
    deletes the draft: that month is not billed then."""

    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, related_name="billed_months")
    month = models.DateField()
    invoice = models.ForeignKey(Invoice, on_delete=models.SET_NULL, null=True, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["contract", "month"], name="uniq_crm_contract_month")
        ]

    def __str__(self):
        return f"{self.contract} {self.month:%Y-%m}"


class ContractUsage(models.Model):
    """The hours of a contract as they were billed, in minutes. A retainer has a
    row for every month, a block has one."""

    contract = models.ForeignKey(Contract, on_delete=models.CASCADE, related_name="usages")
    month = models.DateField()
    used = models.PositiveIntegerField(default=0)
    #: What was included then. Changing the contract later does not change the past.
    included = models.DecimalField(max_digits=10, decimal_places=2)
    #: What was billed on top.
    over = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["contract", "month"], name="uniq_crm_contract_usage")
        ]

    def __str__(self):
        return f"{self.contract} {self.month:%Y-%m}: {self.used}"


class Payment(models.Model):
    """Money that came in for an invoice, or went back: a refund is below zero."""

    CREDIT = "credit"
    METHOD_CHOICES = [
        ("bank", "Bank transfer"),
        ("card", "Card"),
        ("cash", "Cash"),
        ("other", "Other"),
        (CREDIT, "Credit note"),
    ]

    invoice = models.ForeignKey(Invoice, on_delete=models.PROTECT, related_name="payments")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    date = models.DateField(default=timezone.localdate)
    method = models.CharField(max_length=10, choices=METHOD_CHOICES, default="bank")
    reference = models.CharField(max_length=120, blank=True, default="")
    #: What a payment provider calls it. Unique, so it is never counted twice.
    external_id = models.CharField(max_length=255, unique=True, null=True, editable=False)
    credit = models.OneToOneField(
        Invoice, on_delete=models.PROTECT, null=True, editable=False, related_name="used_as"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        editable=False,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["date", "pk"]

    def __str__(self):
        return f"{self.amount} for {self.invoice}"


class InvoiceReminder(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="reminders")
    days = models.PositiveSmallIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["invoice", "days"], name="uniq_crm_invoice_reminder")
        ]

    def __str__(self):
        return f"{self.invoice}: {self.days} days"


class AccountingConnection(models.Model):
    """The books of the consultancy at an accounting service. One is active at a
    time. A row stays when it is disconnected: signing in to the same books again
    goes on with it, and nothing is sent there twice."""

    PROVIDERS = [("qbo", "QuickBooks"), ("xero", "Xero")]

    provider = models.CharField(max_length=10, choices=PROVIDERS)
    #: What the service calls this set of books: a realm or a tenant.
    remote_id = models.CharField(max_length=64)
    name = models.CharField(max_length=200, blank=True, default="")
    country = models.CharField(max_length=10, blank=True, default="")
    active = models.BooleanField(default=True)
    # Encrypted ones are longer, and Intuit's go up to 4,096 characters.
    access_token = EncryptedCharField(max_length=12000, blank=True, default="")
    refresh_token = EncryptedCharField(max_length=4000, blank=True, default="")
    expires_at = models.DateTimeField(null=True)
    #: Invoices from this day on are sent. Empty until the settings were saved
    #: once, and until then nothing is sent.
    since = models.DateField(null=True)
    #: Which of their products, accounts and tax codes ours go to.
    maps = models.JSONField(default=dict, blank=True)
    #: Why nothing is sent although it is active.
    problem = models.CharField(max_length=300, blank=True, default="")
    busy_until = models.DateTimeField(null=True)
    connected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )
    connected_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["provider", "remote_id"], name="uniq_crm_books"),
            models.UniqueConstraint(
                fields=["active"], condition=models.Q(active=True), name="one_active_crm_books"
            ),
        ]

    def __str__(self):
        return f"{self.name} ({self.get_provider_display()})"

    @classmethod
    def current(cls):
        return cls.objects.filter(active=True).first()


class SyncedRow(models.Model):
    """One of our companies, invoices or payments, and what it is in the books.
    It says that the two have to be made the same, not what to do: that is worked
    out from how ours looks when its turn comes."""

    COMPANY, INVOICE, PAYMENT = "company", "invoice", "payment"
    KINDS = [(COMPANY, "Company"), (INVOICE, "Invoice"), (PAYMENT, "Payment")]
    WAITING, DONE, FAILED = "waiting", "done", "failed"
    STATES = [(WAITING, "Waiting"), (DONE, "Sent"), (FAILED, "Not sent")]

    connection = models.ForeignKey(
        AccountingConnection, on_delete=models.CASCADE, related_name="rows"
    )
    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.CASCADE, related_name="+"
    )
    kind = models.CharField(max_length=10, choices=KINDS)
    #: Not a foreign key: a payment that was removed here has to go there too.
    object_id = models.PositiveBigIntegerField()
    name = models.CharField(max_length=200)
    remote_id = models.CharField(max_length=64, blank=True, default="")
    #: The same one is sent when we do not know whether the last try worked.
    key = models.UUIDField(default=uuid.uuid4, editable=False)
    state = models.CharField(max_length=10, choices=STATES, default=WAITING)
    note = models.CharField(max_length=400, blank=True, default="")
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt = models.DateTimeField(default=timezone.now)
    #: Changes when it is queued again, also while it is being sent.
    queued_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    class Meta:
        ordering = ["-updated_at", "-pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "kind", "object_id"], name="uniq_crm_synced_row"
            )
        ]
        indexes = [models.Index(fields=["state", "next_attempt"], name="crm_synced_due")]

    def __str__(self):
        return self.name


def every_part():
    return list(ClientReport.PARTS)


class ClientReport(models.Model):
    """A report about a client's tickets, emailed to the client every month."""

    #: What it can have in it, in the order it is shown.
    PARTS = {
        "tickets": "Tickets opened and solved",
        "speed": "How fast we answered",
        "hours": "Hours worked",
        "ratings": "How satisfied they were",
        "solved": "List of solved tickets",
        "open": "List of tickets still open",
    }
    #: The hour it goes out on its day.
    SEND_HOUR = 7
    MAX_RECIPIENTS = 20

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.CASCADE, related_name="client_reports"
    )
    name = models.CharField(max_length=120)
    recipients = models.JSONField(default=list)
    #: Which of ``PARTS``.
    parts = models.JSONField(default=every_part)
    #: Which of ``client_reports.CHARTS``, in this order.
    charts = models.JSONField(default=list, blank=True)
    intro = models.TextField("a few words at the top", blank=True, default="", max_length=2000)
    #: Not after the 28th: every month has one.
    day_of_month = models.PositiveSmallIntegerField(
        default=1, validators=[MinValueValidator(1), MaxValueValidator(28)]
    )
    enabled = models.BooleanField(default=True)
    #: When it was made or last turned on. A day before this is not caught up on.
    active_since = models.DateTimeField(default=timezone.now, editable=False)
    #: Why the last one could not go out.
    problem = models.CharField(max_length=200, blank=True, default="", editable=False)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="+",
        editable=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()

    class Meta:
        ordering = ["name", "created_at"]

    def __str__(self):
        return self.name


class ClientReportIssue(models.Model):
    """One month of a client report as it was sent, whatever has changed since."""

    report = models.ForeignKey(ClientReport, on_delete=models.CASCADE, related_name="issues")
    #: The first day of the month it is about.
    month = models.DateField()
    data = models.JSONField()
    made_at = models.DateTimeField(default=timezone.now)
    sent_at = models.DateTimeField(null=True)
    emails = models.ManyToManyField("inbox.OutboundEmail", related_name="+")

    class Meta:
        ordering = ["-month"]
        constraints = [
            models.UniqueConstraint(fields=["report", "month"], name="one_client_report_a_month")
        ]

    def __str__(self):
        return f"{self.report}: {self.month:%Y-%m}"
