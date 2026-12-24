from django.db import transaction
from django.utils import timezone
from rest_framework import serializers

from apps.accounts.models import Department, User
from apps.items.models import Item
from apps.projects.models import Issue, Project
from apps.tenancy.addresses import customer_url
from apps.tickets.family import NotAParent, check_parent
from apps.tickets.models import Attachment, Tag, Ticket, TicketMessage
from apps.tickets.services import CLOSED_STATUSES
from apps.tickets.signals import deferred_ticket_created
from apps.wiki.models import Page


class AttachmentSerializer(serializers.ModelSerializer):
    name = serializers.CharField(source="original_name", read_only=True)

    class Meta:
        model = Attachment
        fields = ["id", "name", "content_type", "size"]


class TicketMessageSerializer(serializers.ModelSerializer):
    author = serializers.StringRelatedField(read_only=True)
    attachments = AttachmentSerializer(many=True, read_only=True)

    class Meta:
        model = TicketMessage
        fields = [
            "id",
            "kind",
            "author",
            "body",
            "is_public",
            "from_email",
            "attachments",
            "created_at",
        ]
        read_only_fields = ["id", "author", "created_at"]


class ParentField(serializers.PrimaryKeyRelatedField):
    """Another ticket of the same organization, by id."""

    def get_queryset(self):
        return Ticket.objects.for_org(self.context["request"].organization)


class TicketSerializer(serializers.ModelSerializer):
    created_by = serializers.StringRelatedField(read_only=True)
    assigned_to = serializers.StringRelatedField(read_only=True)
    department = serializers.StringRelatedField(read_only=True)
    message_count = serializers.IntegerField(source="messages.count", read_only=True)
    # Version 1 of the API keeps tags as one comma-separated string.
    tags = serializers.CharField(source="tag_text", required=False, allow_blank=True)
    parent = ParentField(queryset=Ticket.objects.none(), required=False, allow_null=True)

    class Meta:
        model = Ticket
        fields = [
            "id",
            "key",
            "title",
            "description",
            "status",
            "priority",
            "ticket_type",
            "source",
            "created_by",
            "assigned_to",
            "department",
            "requester_email",
            "tags",
            "parent",
            "merged_into",
            "message_count",
            "first_response_due",
            "resolution_due",
            "created_at",
            "updated_at",
            "closed_at",
        ]
        read_only_fields = [
            "id",
            "key",
            "created_by",
            "assigned_to",
            "department",
            "merged_into",
            "message_count",
            "first_response_due",
            "resolution_due",
            "created_at",
            "updated_at",
            "closed_at",
        ]

    def validate_status(self, value):
        now = self.instance.status if self.instance else ""
        if value == "awaiting_approval" and value != now:
            raise serializers.ValidationError("A ticket waits for approval once it is asked for.")
        if self.instance and self.instance.merged_into_id and value != now:
            raise serializers.ValidationError("A merged ticket stays closed.")
        return value

    def validate_parent(self, parent):
        if parent and self.instance:
            try:
                check_parent(self.instance, parent)
            except NotAParent as exc:
                raise serializers.ValidationError(str(exc)) from exc
        elif parent and parent.merged_into_id:
            raise serializers.ValidationError("That ticket was merged into another one.")
        return parent

    def create(self, validated_data):
        text = validated_data.pop("tag_text", "")
        if validated_data.get("status") in CLOSED_STATUSES:
            validated_data["closed_at"] = timezone.now()
        # Rules and webhooks for a new ticket must see its tags.
        with transaction.atomic(), deferred_ticket_created():
            ticket = super().create(validated_data)
            ticket.tags.set(Tag.from_text(text))
        return ticket

    def update(self, instance, validated_data):
        text = validated_data.pop("tag_text", None)
        ticket = super().update(instance, validated_data)
        if text is not None:
            ticket.tags.set(Tag.from_text(text))
        return ticket


class DepartmentSerializer(serializers.ModelSerializer):
    class Meta:
        model = Department
        fields = ["id", "name", "description"]


class UserSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(read_only=True, help_text="Only for admins.")

    class Meta:
        model = User
        fields = ["id", "username", "first_name", "last_name", "role", "department", "email"]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if self.context["request"].user.role != "admin":
            del data["email"]
        return data


class ArticleSerializer(serializers.ModelSerializer):
    space = serializers.CharField(source="space.name", read_only=True)
    url = serializers.SerializerMethodField(help_text="Its page in the help center.")

    class Meta:
        model = Page
        fields = ["id", "title", "slug", "space", "summary", "body", "url", "updated_at"]

    def get_url(self, page) -> str:
        return customer_url(self.context["request"], "help:article", slug=page.slug)


class ItemSerializer(serializers.ModelSerializer):
    kind = serializers.CharField(source="kind.slug", read_only=True)
    owner = serializers.StringRelatedField(read_only=True)
    department = serializers.StringRelatedField(read_only=True)

    class Meta:
        model = Item
        fields = [
            "id",
            "name",
            "kind",
            "owner",
            "department",
            "vendor",
            "warranty_end",
            "notes",
            "attributes",
            "vigil_host_id",
            "created_at",
            "updated_at",
        ]


class ProjectSerializer(serializers.ModelSerializer):
    lead = serializers.StringRelatedField(read_only=True)
    department = serializers.StringRelatedField(read_only=True)

    class Meta:
        model = Project
        fields = [
            "id",
            "key",
            "name",
            "description",
            "method",
            "lead",
            "department",
            "is_archived",
            "created_at",
        ]


class IssueSerializer(serializers.ModelSerializer):
    key = serializers.CharField(read_only=True, help_text="For example WEB-12.")
    project = serializers.CharField(source="project.key", read_only=True)
    column = serializers.CharField(source="column.name", default=None, read_only=True)
    status = serializers.CharField(
        source="column.category",
        default=None,
        read_only=True,
        help_text="todo, in_progress or done; null in the backlog.",
    )
    sprint = serializers.CharField(source="sprint.name", default=None, read_only=True)
    assignee = serializers.StringRelatedField(read_only=True)
    reporter = serializers.StringRelatedField(read_only=True)

    class Meta:
        model = Issue
        fields = [
            "id",
            "key",
            "project",
            "type",
            "title",
            "description",
            "status",
            "column",
            "sprint",
            "priority",
            "labels",
            "story_points",
            "parent",
            "assignee",
            "reporter",
            "created_at",
            "updated_at",
            "completed_at",
        ]
