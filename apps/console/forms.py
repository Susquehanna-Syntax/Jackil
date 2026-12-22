from django import forms
from django.db.models import Q

from apps.inbox.models import Inbox
from apps.tenancy.access import staff_of
from apps.tenancy.forms import TenantFormMixin

# Password fields we keep unchanged when the admin leaves them blank on edit.
SECRET_FIELDS = ("smtp_password", "imap_password")


class InboxForm(TenantFormMixin, forms.ModelForm):
    class Meta:
        model = Inbox
        fields = [
            "name",
            "email_address",
            "is_default",
            "active",
            "signature",
            "default_department",
            "default_priority",
            "default_assignee",
            "smtp_host",
            "smtp_port",
            "smtp_username",
            "smtp_password",
            "smtp_use_tls",
            "imap_host",
            "imap_port",
            "imap_username",
            "imap_password",
            "imap_use_ssl",
            "imap_folder",
        ]
        widgets = {
            "smtp_password": forms.PasswordInput(render_value=False),
            "imap_password": forms.PasswordInput(render_value=False),
            "signature": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Attach design-system classes to each widget.
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault("class", "form-check")
            elif isinstance(widget, forms.Textarea):
                widget.attrs.setdefault("class", "form-textarea")
            elif isinstance(widget, forms.Select):
                widget.attrs.setdefault("class", "form-select")
            else:
                widget.attrs.setdefault("class", "form-input")
        # On edit, blank password means "keep the stored value".
        if self.instance and self.instance.pk:
            for field in SECRET_FIELDS:
                self.fields[field].required = False
                self.fields[field].widget.attrs["placeholder"] = "•••••• (unchanged)"
        # Optional routing defaults: an omitted priority falls back to the
        # model default rather than rejecting the whole form.
        self.fields["default_priority"].required = False

    def clean(self):
        cleaned = super().clean()
        if self.instance and self.instance.pk:
            for field in SECRET_FIELDS:
                if not cleaned.get(field):
                    cleaned[field] = getattr(self.instance, field)
        if not cleaned.get("default_priority"):
            cleaned["default_priority"] = self.instance.default_priority or "medium"
        return cleaned


def macro_form_class():
    from apps.automation.macros import PLACEHOLDERS
    from apps.automation.models import Macro

    class MacroForm(TenantFormMixin, forms.ModelForm):
        class Meta:
            model = Macro
            fields = ["name", "body", "is_shared"]
            widgets = {"body": forms.Textarea(attrs={"rows": 6})}

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.fields["body"].help_text = "Placeholders: " + ", ".join(
                "{{" + name + "}}" for name in PLACEHOLDERS
            )
            for field in self.fields.values():
                w = field.widget
                if isinstance(w, forms.CheckboxInput):
                    w.attrs.setdefault("class", "form-check")
                elif isinstance(w, forms.Textarea):
                    w.attrs.setdefault("class", "form-textarea")
                else:
                    w.attrs.setdefault("class", "form-input")

    return MacroForm


def assignment_group_form_class():
    from apps.accounts.models import User
    from apps.automation.models import AssignmentGroup

    class AssignmentGroupForm(TenantFormMixin, forms.ModelForm):
        class Meta:
            model = AssignmentGroup
            fields = ["name", "strategy", "members"]
            widgets = {"members": forms.SelectMultiple(attrs={"size": 8})}

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # Only users an assignment could land on are worth picking, but
            # current members stay offered so editing cannot silently drop
            # one that has gone inactive or changed role.
            staff = staff_of(self.instance.organization).filter(is_active=True)
            eligible = Q(pk__in=staff.values("pk"))
            if self.instance.pk:
                eligible |= Q(pk__in=self.instance.members.values("pk"))
            self.fields["members"].queryset = User.objects.filter(eligible).order_by("username")
            for field in self.fields.values():
                w = field.widget
                if isinstance(w, forms.CheckboxInput):
                    w.attrs.setdefault("class", "form-check")
                elif isinstance(w, forms.Select):
                    w.attrs.setdefault("class", "form-select")
                else:
                    w.attrs.setdefault("class", "form-input")

    return AssignmentGroupForm


def webhook_form_class():
    from apps.api.models import Webhook

    class WebhookForm(TenantFormMixin, forms.ModelForm):
        class Meta:
            model = Webhook
            fields = ["name", "url", "event", "is_active"]

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            for field in self.fields.values():
                w = field.widget
                if isinstance(w, forms.CheckboxInput):
                    w.attrs.setdefault("class", "form-check")
                elif isinstance(w, forms.Select):
                    w.attrs.setdefault("class", "form-select")
                else:
                    w.attrs.setdefault("class", "form-input")

    return WebhookForm


def customfield_form_class():
    from apps.customfields.models import CustomField

    class CustomFieldForm(TenantFormMixin, forms.ModelForm):
        class Meta:
            model = CustomField
            fields = [
                "label",
                "field_type",
                "choices",
                "help_text",
                "required",
                "is_active",
                "order",
            ]
            widgets = {"choices": forms.Textarea(attrs={"rows": 4})}

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            for field in self.fields.values():
                w = field.widget
                if isinstance(w, forms.CheckboxInput):
                    w.attrs.setdefault("class", "form-check")
                elif isinstance(w, forms.Textarea):
                    w.attrs.setdefault("class", "form-textarea")
                elif isinstance(w, forms.Select):
                    w.attrs.setdefault("class", "form-select")
                else:
                    w.attrs.setdefault("class", "form-input")

    return CustomFieldForm


def requestform_form_class():
    from apps.customfields.models import RequestForm

    class RequestFormForm(TenantFormMixin, forms.ModelForm):
        class Meta:
            model = RequestForm
            fields = ["name", "description", "intro", "department", "is_active", "order"]
            widgets = {"intro": forms.Textarea(attrs={"rows": 3})}

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            for field in self.fields.values():
                w = field.widget
                if isinstance(w, forms.CheckboxInput):
                    w.attrs.setdefault("class", "form-check")
                elif isinstance(w, forms.Textarea):
                    w.attrs.setdefault("class", "form-textarea")
                elif isinstance(w, forms.Select):
                    w.attrs.setdefault("class", "form-select")
                else:
                    w.attrs.setdefault("class", "form-input")

    return RequestFormForm


def sla_policy_form_class():
    from apps.sla.models import SLAPolicy

    class SLAPolicyForm(TenantFormMixin, forms.ModelForm):
        class Meta:
            model = SLAPolicy
            fields = ["name", "department", "is_default", "active"]

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            for field in self.fields.values():
                w = field.widget
                if isinstance(w, forms.CheckboxInput):
                    w.attrs.setdefault("class", "form-check")
                elif isinstance(w, forms.Select):
                    w.attrs.setdefault("class", "form-select")
                else:
                    w.attrs.setdefault("class", "form-input")

        def _get_validation_exclusions(self):
            # SLAPolicy.save() takes the fallback from the previous policy, so
            # the one-default index would reject every save made through here.
            exclusions = super()._get_validation_exclusions()
            exclusions.add("is_default")
            return exclusions

    return SLAPolicyForm
