from django.contrib import admin

from .models import Attachment, Tag, Ticket, TicketEvent, TicketMessage
from .services import record_event


@admin.register(Ticket)
class TicketAdmin(admin.ModelAdmin):
    list_display = [
        "title",
        "status",
        "priority",
        "created_by",
        "assigned_to",
        "department",
        "created_at",
    ]
    list_filter = ["status", "priority", "ticket_type", "department"]
    search_fields = ["title", "description"]
    readonly_fields = ["created_at", "updated_at", "closed_at", "parent"]
    actions = ["bulk_open", "bulk_in_progress", "bulk_close"]

    # Ticket field -> kind of history event.
    RECORDED = {  # noqa: RUF012
        "status": "status",
        "priority": "priority",
        "assigned_to": "assignee",
        "due_at": "due",
    }

    def save_model(self, request, obj, form, change):
        changed = [f for f in self.RECORDED if f in form.changed_data] if change else []
        before = Ticket.objects.filter(pk=obj.pk).first() if changed else None
        super().save_model(request, obj, form, change)
        if before is None:
            return
        for field in changed:
            record_event(
                obj,
                request.user,
                self.RECORDED[field],
                field,
                getattr(before, field),
                getattr(obj, field),
            )

    def get_deleted_objects(self, objs, request):
        # History is read-only on its own pages; it still goes with its ticket.
        to_delete, count, perms_needed, protected = super().get_deleted_objects(objs, request)
        perms_needed.discard(TicketEvent._meta.verbose_name)
        return to_delete, count, perms_needed, protected

    def _bulk_status(self, request, queryset, status):
        changing = list(queryset.exclude(status=status))
        queryset.update(status=status)
        for ticket in changing:
            record_event(ticket, request.user, "status", "status", ticket.status, status)

    def bulk_open(self, request, queryset):
        self._bulk_status(request, queryset, "open")

    bulk_open.short_description = "Set selected tickets to Open"

    def bulk_in_progress(self, request, queryset):
        self._bulk_status(request, queryset, "in_progress")

    bulk_in_progress.short_description = "Set selected tickets to In Progress"

    def bulk_close(self, request, queryset):
        self._bulk_status(request, queryset, "closed")

    bulk_close.short_description = "Set selected tickets to Closed"


@admin.register(TicketMessage)
class TicketMessageAdmin(admin.ModelAdmin):
    list_display = ["ticket", "author", "kind", "is_public", "created_at"]
    list_filter = ["kind", "is_public"]
    search_fields = ["body"]


@admin.register(TicketEvent)
class TicketEventAdmin(admin.ModelAdmin):
    list_display = ["ticket", "kind", "field", "old_value", "new_value", "actor", "created_at"]
    list_filter = ["kind"]
    readonly_fields = [f.name for f in TicketEvent._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Attachment)
class AttachmentAdmin(admin.ModelAdmin):
    list_display = ["ticket", "message", "original_name", "size_display", "created_at"]
    list_filter = ["content_type"]


@admin.register(Tag)
class TagAdmin(admin.ModelAdmin):
    search_fields = ["name"]
