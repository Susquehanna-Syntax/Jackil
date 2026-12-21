from django.contrib import admin

from .models import ApiKey, Webhook


@admin.register(ApiKey)
class ApiKeyAdmin(admin.ModelAdmin):
    list_display = ["prefix", "name", "user", "is_active"]
    # key_hash/raw material must never surface in the admin.
    fields = ["name", "user", "is_active"]


@admin.register(Webhook)
class WebhookAdmin(admin.ModelAdmin):
    list_display = ["name", "event", "url", "is_active", "last_status"]
    list_filter = ["event", "is_active"]
    # The signing secret must never surface in the admin (issue #42).
    exclude = ["secret"]
