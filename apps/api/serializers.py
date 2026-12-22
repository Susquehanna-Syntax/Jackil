from django.db import transaction
from rest_framework import serializers

from apps.tickets.models import Tag, Ticket, TicketMessage
from apps.tickets.signals import deferred_ticket_created


class TicketMessageSerializer(serializers.ModelSerializer):
    author = serializers.StringRelatedField(read_only=True)

    class Meta:
        model = TicketMessage
        fields = ["id", "kind", "author", "body", "is_public", "from_email", "created_at"]
        read_only_fields = ["id", "author", "created_at"]


class TicketSerializer(serializers.ModelSerializer):
    created_by = serializers.StringRelatedField(read_only=True)
    assigned_to = serializers.StringRelatedField(read_only=True)
    department = serializers.StringRelatedField(read_only=True)
    message_count = serializers.IntegerField(source="messages.count", read_only=True)
    # Version 1 of the API keeps tags as one comma-separated string.
    tags = serializers.CharField(source="tag_text", required=False, allow_blank=True)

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
        return value

    def create(self, validated_data):
        text = validated_data.pop("tag_text", "")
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
