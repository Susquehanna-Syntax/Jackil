from django.utils import timezone
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework import authentication, exceptions

from apps.tenancy.access import in_organization

from .models import ApiKey


class ApiKeyAuthentication(authentication.BaseAuthentication):
    """Authenticate via ``Authorization: Api-Key <key>`` header."""

    keyword = "Api-Key"

    def authenticate(self, request):
        auth = authentication.get_authorization_header(request).split()
        if not auth or auth[0].decode().lower() != self.keyword.lower():
            return None
        if len(auth) != 2:
            raise exceptions.AuthenticationFailed("Invalid Api-Key header.")
        raw_key = auth[1].decode()
        try:
            api_key = ApiKey.objects.select_related("user", "organization").get(
                key_hash=ApiKey.hash_key(raw_key), is_active=True, user__is_active=True
            )
        except ApiKey.DoesNotExist:
            raise exceptions.AuthenticationFailed("Invalid or inactive API key.") from None
        user = api_key.user
        if not in_organization(user, api_key.organization_id):
            raise exceptions.AuthenticationFailed("The key's user left its organization.")
        # A key works in its own organization, whatever others its user is in.
        user.key_organization_id = api_key.organization_id
        user._organization_ids = {api_key.organization_id}
        request._request.organization = api_key.organization
        ApiKey.objects.filter(pk=api_key.pk).update(last_used_at=timezone.now())
        return (user, api_key)

    def authenticate_header(self, request):
        # Presence of this header makes DRF return 401 (not 403) on auth failure.
        return self.keyword


class ApiKeyAuthenticationExtension(OpenApiAuthenticationExtension):
    target_class = ApiKeyAuthentication
    name = "apiKeyAuth"

    def get_security_definition(self, auto_schema):
        return {
            "type": "apiKey",
            "in": "header",
            "name": "Authorization",
            "description": "API key in the format `Api-Key <key>`.",
        }
