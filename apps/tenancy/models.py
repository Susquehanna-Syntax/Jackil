import re
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q

#: The instance's own address, which belongs to no single organization.
MAIN_DOMAIN = urlsplit(settings.SITE_URL).hostname

DOMAIN_RE = re.compile(
    r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
)


def default_organization_id():
    """FK default: a row nobody placed joins the default organization."""
    return Organization.default().pk


class Organization(models.Model):
    """A tenant scope (issue #16): portals serve departments, not client orgs.

    Every tenant row belongs to exactly one organization; a fresh instance
    keeps its data in the single default row.
    """

    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=60, unique=True)
    ticket_key_prefix = models.CharField(max_length=10)
    custom_domain = models.CharField(
        max_length=253,
        unique=True,
        null=True,
        blank=True,
        help_text=(
            "The organization's own address, such as help.acme.com. Also list it in "
            "JACKIL_ALLOWED_HOSTS and point its DNS here."
        ),
    )
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            # Exactly one default org per instance — a partial unique index,
            # so any number of non-default rows stay allowed.
            models.UniqueConstraint(
                fields=["is_default"],
                condition=Q(is_default=True),
                name="uniq_one_default_organization",
            )
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        self.custom_domain = (self.custom_domain or "").strip().rstrip(".").lower() or None
        if self.custom_domain and not DOMAIN_RE.fullmatch(self.custom_domain):
            raise ValidationError({"custom_domain": "Enter only the name, such as help.acme.com."})
        if self.custom_domain and self.custom_domain == MAIN_DOMAIN:
            raise ValidationError({"custom_domain": "This is the address of Jackil itself."})
        # Mail is matched to tickets by "[TKT-12]", so the prefix has to look like one.
        if not re.fullmatch(r"[A-Z][A-Z0-9]{1,9}", self.ticket_key_prefix or ""):
            raise ValidationError(
                {"ticket_key_prefix": "Use 2 to 10 capital letters or digits, a letter first."}
            )

    @classmethod
    def default(cls):
        """The instance's default organization, created on first use."""
        org, _ = cls.objects.get_or_create(
            is_default=True,
            defaults={
                "name": "Default",
                "slug": "default",
                "ticket_key_prefix": settings.TICKET_KEY_PREFIX,
                "is_default": True,
            },
        )
        return org


class OrganizationMembership(models.Model):
    """A further organization a staff member works in, besides their home one.

    Customers do not use these: ``User.organization`` is the only one they see.
    ``role`` is not consulted yet; what someone may do comes from ``User.role``.
    """

    ROLE_CHOICES = [("agent", "Agent"), ("admin", "Admin")]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="memberships"
    )
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="memberships"
    )
    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default="agent")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [("user", "organization")]
        ordering = ["pk"]

    def __str__(self):
        return f"{self.user} — {self.organization} ({self.get_role_display()})"


class OrganizationChild(models.Model):
    """Abstract: a child row takes its parent's organization, not the default.

    ``default_organization_id`` would otherwise drop every new child in the
    default organization, splitting it from its ticket or kind (16.1 review).
    An explicitly passed organization is kept, so imports can override.
    """

    #: Name of the parent FK field whose organization children inherit.
    organization_parent_field = "ticket"

    class Meta:
        abstract = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Manager.create() funnels values through the constructor, so presence
        # in kwargs is exactly "the caller set the organization".
        self._organization_given = "organization" in kwargs or "organization_id" in kwargs

    def save(self, *args, **kwargs):
        if self._state.adding and not self._organization_given:
            parent = getattr(self, self.organization_parent_field, None)
            if parent is not None:
                self.organization_id = parent.organization_id
        super().save(*args, **kwargs)
