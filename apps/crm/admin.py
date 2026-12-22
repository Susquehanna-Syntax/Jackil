from django.contrib import admin

from .models import Activity, CompanyProfile, ContactProfile


@admin.register(CompanyProfile)
class CompanyProfileAdmin(admin.ModelAdmin):
    list_display = ("organization", "status", "account_owner")
    list_filter = ("status",)
    search_fields = ("organization__name",)
    autocomplete_fields = ["organization", "account_owner"]


@admin.register(ContactProfile)
class ContactProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "job_title", "primary", "billing_contact")
    search_fields = ("user__username", "user__email")
    autocomplete_fields = ["user"]


@admin.register(Activity)
class ActivityAdmin(admin.ModelAdmin):
    list_display = ("subject", "kind", "organization", "owner", "due_at", "done_at")
    list_filter = ("kind",)
    search_fields = ("subject", "organization__name")
    autocomplete_fields = ["organization", "contact", "owner"]
