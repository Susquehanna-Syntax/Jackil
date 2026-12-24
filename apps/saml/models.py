"""SAML configuration and the identity mapping.

Local username/password sign-in always keeps working: SAML is additive,
and an admin can always get in when the identity provider is down.
"""

from django.conf import settings as django_settings
from django.db import models

#: Entra ID sends it without being told to.
ENTRA_OBJECT_ID = "http://schemas.microsoft.com/identity/claims/objectidentifier"


class SamlConfig(models.Model):
    """Singleton (pk=1): the identity provider this Jackil signs people in with."""

    ROLE_CHOICES = [("customer", "Customer"), ("agent", "Support Assistant")]

    enabled = models.BooleanField(default=False)
    idp_entity_id = models.CharField(max_length=300, blank=True, default="")
    idp_sso_url = models.URLField(blank=True, default="")
    idp_x509_cert = models.TextField(blank=True, default="", help_text="PEM body or full PEM")
    email_attribute = models.CharField(max_length=120, blank=True, default="email")
    name_attribute = models.CharField(max_length=120, blank=True, default="name")
    new_user_role = models.CharField(max_length=10, choices=ROLE_CHOICES, default="customer")
    allow_new_users = models.BooleanField(default=True)
    # By the person's id in the directory, never by their address: some
    # directories let people change that themselves.
    link_synced_accounts = models.BooleanField(default=False)
    directory_id_attribute = models.CharField(max_length=200, blank=True, default=ENTRA_OBJECT_ID)

    def __str__(self) -> str:
        return f"saml:{self.idp_entity_id or '(unset)'} ({'on' if self.enabled else 'off'})"

    @classmethod
    def get_solo(cls):
        solo, _created = cls.objects.get_or_create(pk=1)
        return solo


class SamlIdentity(models.Model):
    """Maps an identity provider NameID to a local user.

    The mapping row — never a username match — is what lets SAML adopt an
    install safely: an admin links accounts by hand, and creating a local
    "alice" can never be claimed by the IdP's alice. The one exception is an
    account that the directory sync made, if the settings allow it.
    """

    user = models.OneToOneField(
        django_settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="saml_identity",
    )
    name_id = models.CharField(max_length=255, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"{self.user} ↔ saml:{self.name_id}"


class SamlUsedRequest(models.Model):
    """A sign-in request id that has been answered once. Kept in the database so
    every worker sees it; rows older than a pending request's lifetime are pruned."""

    request_id = models.CharField(max_length=255, unique=True)
    used_at = models.DateTimeField(auto_now_add=True, db_index=True)

    def __str__(self):
        return self.request_id
