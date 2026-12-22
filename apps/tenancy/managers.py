"""Queryset helpers for rows that live inside an organization (issue #16)."""

from django.db import models

from .access import organizations_for


class TenantQuerySet(models.QuerySet):
    #: The lookup that leads from a row to its organization.
    organization_path = "organization"

    def for_org(self, organization):
        """Rows of *organization* only; a request without one sees nothing."""
        if organization is None:
            return self.none()
        return self.filter(**{self.organization_path: organization})

    def for_user(self, user):
        """Rows of every organization *user* belongs to, for what follows the
        person rather than the page: links, chips, previews."""
        if user is None or not user.is_authenticated:
            return self.none()
        return self.filter(**{f"{self.organization_path}__in": organizations_for(user)})


TenantManager = models.Manager.from_queryset(TenantQuerySet)
