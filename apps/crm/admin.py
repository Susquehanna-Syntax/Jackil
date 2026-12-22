from django.contrib import admin

from .models import Activity, CompanyProfile, ContactProfile, Deal, Pipeline, Quote, Stage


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


class StageInline(admin.TabularInline):
    model = Stage
    extra = 0


@admin.register(Pipeline)
class PipelineAdmin(admin.ModelAdmin):
    list_display = ("name", "is_default")
    inlines = [StageInline]


@admin.register(Deal)
class DealAdmin(admin.ModelAdmin):
    list_display = ("title", "organization", "stage", "owner", "expected_close")
    list_filter = ("stage",)
    search_fields = ("title", "organization__name")
    autocomplete_fields = ["organization", "contact", "owner"]
    # A move writes history and closes the deal, so it is made on the board.
    readonly_fields = ["stage", "lost_reason", "closed_at"]

    def has_add_permission(self, request):
        return False


@admin.register(Quote)
class QuoteAdmin(admin.ModelAdmin):
    """To look at. A quote is numbered and added up on its own pages."""

    list_display = ("number", "version", "organization", "title", "status")
    list_filter = ("status",)
    search_fields = ("number", "title", "organization__name")
    exclude = ["pdf"]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False  # its number would be missing
