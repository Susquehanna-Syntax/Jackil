from django.contrib.auth.models import AbstractUser, UserManager
from django.db import models
from django.utils import timezone

from apps.tenancy.managers import TenantManager
from apps.tenancy.models import default_organization_id


class JackilUserManager(UserManager):
    def create_superuser(self, username, email=None, password=None, **extra_fields):
        # A superuser is a Jackil admin by default.
        extra_fields.setdefault("role", "admin")
        return super().create_superuser(username, email, password, **extra_fields)


class User(AbstractUser):
    ROLE_CHOICES = [
        ("customer", "Customer"),
        ("agent", "Support Assistant"),
        ("admin", "Admin"),
    ]

    role = models.CharField(max_length=20, choices=ROLE_CHOICES, default="customer")
    department = models.CharField(max_length=100, blank=True, default="")
    phone = models.CharField(max_length=20, blank=True, default="")
    avatar_color = models.CharField(max_length=20, default="lavender")
    avatar = models.TextField(
        blank=True, default="", help_text="Base64-encoded profile image data URI"
    )
    preferences = models.JSONField(default=dict, blank=True)
    # A customer who may be asked to approve tickets, and in which organization
    # they were chosen for it: the choice does not move along with the account.
    approves_in = models.ForeignKey(
        "tenancy.Organization",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="customer_approvers",
        help_text="For a customer: may approve tickets there, if it is their organization.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # Home organization (issue #16). A customer sees only this one; staff may
    # hold OrganizationMemberships in others too. No field default: Django builds
    # a bare User() in its system checks, before the table exists.
    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, null=True, blank=True
    )

    objects = JackilUserManager()

    def __str__(self):
        return self.get_username()

    def save(self, *args, **kwargs):
        if self._state.adding and self.organization_id is None:
            self.organization_id = default_organization_id()
        super().save(*args, **kwargs)

    @property
    def avatar_initials(self):
        parts = self.get_full_name().split()
        if len(parts) > 1:
            return f"{parts[0][0]}{parts[-1][0]}"
        return self.username[:2].upper()


class Department(models.Model):
    organization = models.ForeignKey(
        "tenancy.Organization", on_delete=models.PROTECT, default=default_organization_id
    )
    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    # Told about new tickets nobody has yet (#45). Empty: every agent is.
    members = models.ManyToManyField(User, blank=True, related_name="departments")
    created_at = models.DateTimeField(auto_now_add=True)

    objects = TenantManager()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "name"], name="uniq_department_organization_name"
            )
        ]

    def __str__(self):
        return self.name


class LoginAttempt(models.Model):
    """One failed sign-in guess, counted by ``apps.accounts.throttle``.

    Rows rather than cache keys: the default cache is a per-process LocMem and
    gunicorn runs three workers, so a cached counter would hand out five
    guesses per worker instead of five per account.
    """

    username = models.CharField(max_length=150, blank=True, db_index=True)
    ip = models.GenericIPAddressField(null=True, blank=True, db_index=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    def __str__(self):
        # Deliberately no username: a model's repr is the thing that ends up in
        # a log line.
        return f"failed sign-in from {self.ip or 'an unknown address'}"
