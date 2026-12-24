from django.contrib import admin

from .models import Organization, OrganizationMembership


class MembershipInline(admin.TabularInline):
    model = OrganizationMembership
    extra = 0
    autocomplete_fields = ["user"]


@admin.register(Organization)
class OrganizationAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "slug",
        "ticket_key_prefix",
        "custom_domain",
        "is_default",
        "created_at",
    )
    search_fields = ("name", "slug")
    inlines = [MembershipInline]
