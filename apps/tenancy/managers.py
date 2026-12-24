"""Queryset helpers for rows that live inside an organization (issue #16)."""

from django.db import models


class TenantQuerySet(models.QuerySet):
    def for_org(self, organization):
        """Rows of *organization* only; a request without one sees nothing."""
        if organization is None:
            return self.none()
        return self.filter(organization=organization)


TenantManager = models.Manager.from_queryset(TenantQuerySet)
