from django import forms
from django.contrib import admin

from apps.console.forms import SECRET_FIELDS

from .models import Inbox


class InboxAdminForm(forms.ModelForm):
    class Meta:
        model = Inbox
        fields = [
            "name",
            "email_address",
            "is_default",
            "active",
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
            "signature",
            "last_polled_at",
            "last_poll_status",
            "last_seen_uid",
            "created_at",
        ]
        widgets = {name: forms.PasswordInput(render_value=False) for name in SECRET_FIELDS}

    def clean(self):
        cleaned = super().clean()
        if self.instance and self.instance.pk:
            # Write-only: the decrypted value is never rendered, so blank
            # means "keep the stored value" (same contract as InboxForm).
            for name in SECRET_FIELDS:
                if not cleaned.get(name):
                    cleaned[name] = getattr(self.instance, name)
        return cleaned


@admin.register(Inbox)
class InboxAdmin(admin.ModelAdmin):
    list_display = ["name", "email_address", "is_default", "active"]
    form = InboxAdminForm
