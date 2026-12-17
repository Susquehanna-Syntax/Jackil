from django.conf import settings
from django.db import models
from django.db.models import Q


def default_organization_id():
    """FK default: new rows join the default org until 16.2 scopes requests."""
    return Organization.default().pk


class Organization(models.Model):
    """A tenant scope (issue #16): portals serve departments, not client orgs.

    Every tenant row belongs to exactly one organization; a fresh instance
    keeps its data in the single default row.
    """

    name = models.CharField(max_length=120)
    slug = models.SlugField(max_length=60, unique=True)
    ticket_key_prefix = models.CharField(max_length=10)
    #: Optional customer-facing domain for this org's portals (phase 16.5).
    custom_domain = models.CharField(max_length=253, unique=True, null=True, blank=True)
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
