"""Forms for rows that live inside an organization (issue #16)."""

from django.contrib.auth import get_user_model

from .access import staff_of


class TenantFormMixin:
    """A ModelForm for one organization's row.

    A new row joins *organization*, and every choice of another row offers only
    that organization's rows and staff, so posting a foreign id is an error.
    """

    def __init__(self, *args, organization, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance._state.adding:
            self.instance.organization = organization
        for field in self.fields.values():
            choices = getattr(field, "queryset", None)
            if choices is None:
                continue
            if choices.model is get_user_model():
                field.queryset = choices.filter(pk__in=staff_of(organization).values("pk"))
            else:
                field.queryset = choices.filter(organization=organization)
