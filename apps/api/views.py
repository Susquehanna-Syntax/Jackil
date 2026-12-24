from django.db import transaction
from django.db.models import Q
from django.http import Http404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import permissions, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from apps.accounts.models import Department, User
from apps.items.models import Item
from apps.projects.models import Column, Issue, Project
from apps.tickets.family import set_parent
from apps.tickets.models import Attachment, Ticket
from apps.tickets.permissions import can_download_attachment
from apps.tickets.services import (
    AttachmentTooLarge,
    attachment_response,
    change_status_and_priority,
    post_message,
    record_type_change,
)
from apps.wiki.models import Page

from .serializers import (
    ArticleSerializer,
    DepartmentSerializer,
    IssueSerializer,
    ItemSerializer,
    ProjectSerializer,
    TicketMessageSerializer,
    TicketSerializer,
    UserSerializer,
)

MERGED = {"detail": "This ticket was merged; write on the ticket in merged_into."}


class IsStaff(permissions.BasePermission):
    """Only agents/admins may use the API."""

    def has_permission(self, request, view):
        return bool(
            request.user
            and request.user.is_authenticated
            and getattr(request.user, "role", "") in ("agent", "admin")
        )


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                "status",
                OpenApiTypes.STR,
                OpenApiParameter.QUERY,
                enum=[value for value, _ in Ticket.STATUS_CHOICES],
            ),
            OpenApiParameter(
                "priority",
                OpenApiTypes.STR,
                OpenApiParameter.QUERY,
                enum=[value for value, _ in Ticket.PRIORITY_CHOICES],
            ),
            OpenApiParameter(
                "type",
                OpenApiTypes.STR,
                OpenApiParameter.QUERY,
                enum=[value for value, _ in Ticket.TYPE_CHOICES],
            ),
        ]
    )
)
class TicketViewSet(viewsets.ModelViewSet):
    # Let schema generation infer the integer lookup without a request organization.
    queryset = Ticket.objects.none()
    serializer_class = TicketSerializer
    permission_classes = [IsStaff]
    # No DELETE route: tickets keep their history, so they are never deleted.
    http_method_names = ["get", "post", "put", "patch", "head", "options"]

    def get_queryset(self):
        qs = (
            Ticket.objects.for_org(self.request.organization)
            .select_related("created_by", "assigned_to", "department")
            .prefetch_related("tags")
        )
        status_param = self.request.query_params.get("status")
        priority = self.request.query_params.get("priority")
        ticket_type = self.request.query_params.get("type")
        if ticket_type:
            qs = qs.filter(ticket_type=ticket_type)
        if status_param:
            qs = qs.filter(status=status_param)
        if priority:
            qs = qs.filter(priority=priority)
        return qs

    def perform_create(self, serializer):
        serializer.save(
            created_by=self.request.user, source="api", organization=self.request.organization
        )

    def perform_update(self, serializer):
        # Status and priority go through the service so every path records the
        # system event, keeps closed_at on transitions, and fires the signals
        # (SLA pause/resume, automations, webhooks). DRF's ChoiceField has
        # already rejected invalid values with a 400.
        status = serializer.validated_data.pop("status", None)
        priority = serializer.validated_data.pop("priority", None)
        parent = serializer.validated_data.pop("parent", serializer.instance.parent)
        set_parent(serializer.instance, parent, self.request.user)
        old_type = serializer.instance.ticket_type
        ticket = serializer.save()
        record_type_change(ticket, self.request.user, old_type)
        change_status_and_priority(ticket, self.request.user, status=status, priority=priority)

    @extend_schema(
        methods=["GET"],
        responses={
            200: {
                "type": "array",
                "items": {"$ref": "#/components/schemas/TicketMessage"},
            }
        },
    )
    @extend_schema(
        methods=["POST"],
        request=TicketMessageSerializer,
        responses={201: TicketMessageSerializer},
    )
    @action(detail=True, methods=["get", "post"])
    def messages(self, request, pk=None):
        ticket = self.get_object()
        if request.method == "POST":
            body = str(request.data.get("body") or "").strip()
            kind = request.data.get("kind", "reply")
            if kind not in ("reply", "note"):
                kind = "reply"
            if not body:
                return Response({"detail": "body is required."}, status=400)
            if ticket.merged_into_id:
                return Response(MERGED, status=409)
            msg = post_message(ticket, request.user, body, kind=kind)
            return Response(TicketMessageSerializer(msg).data, status=201)
        qs = ticket.messages.select_related("author").prefetch_related("attachments")
        return Response(TicketMessageSerializer(qs.order_by("created_at"), many=True).data)

    @extend_schema(
        request={
            "multipart/form-data": {
                "type": "object",
                "properties": {
                    "files": {"type": "array", "items": {"type": "string", "format": "binary"}},
                    "body": {"type": "string"},
                    "kind": {"type": "string", "enum": ["note", "reply"], "default": "note"},
                },
                "required": ["files"],
            }
        },
        responses={201: TicketMessageSerializer},
    )
    @action(detail=True, methods=["post"], parser_classes=[MultiPartParser])
    def attachments(self, request, pk=None):
        """Add files to the ticket in a new message: an internal note, unless
        ``kind`` is ``reply``, which the customer sees and is emailed."""
        ticket = self.get_object()
        files = request.FILES.getlist("files")
        if not files:
            return Response({"detail": "files is required."}, status=400)
        if ticket.merged_into_id:
            return Response(MERGED, status=409)
        kind = "reply" if request.data.get("kind") == "reply" else "note"
        body = request.data.get("body", "").strip()
        try:
            with transaction.atomic():
                msg = post_message(ticket, request.user, body, kind=kind, files=files)
        except AttachmentTooLarge as exc:
            return Response({"detail": f"{exc.name} is over the size limit."}, status=413)
        return Response(TicketMessageSerializer(msg).data, status=201)


class AttachmentViewSet(viewsets.GenericViewSet):
    queryset = Attachment.objects.none()
    permission_classes = [IsStaff]

    def get_queryset(self):
        own = Attachment.objects.filter(ticket__organization=self.request.organization)
        return own.select_related("ticket", "message")

    @extend_schema(responses={(200, "application/octet-stream"): OpenApiTypes.BINARY})
    def retrieve(self, request, pk=None):
        """The file itself."""
        attachment = self.get_object()
        if not can_download_attachment(request.user, attachment):
            raise Http404
        return attachment_response(attachment)


class DepartmentViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Department.objects.none()
    serializer_class = DepartmentSerializer
    permission_classes = [IsStaff]

    def get_queryset(self):
        return Department.objects.for_org(self.request.organization).order_by("name")


class UserViewSet(viewsets.ReadOnlyModelViewSet):
    """The active accounts of the organization, staff who joined it included."""

    queryset = User.objects.none()
    serializer_class = UserSerializer
    permission_classes = [IsStaff]

    def get_queryset(self):
        here = self.request.organization
        people = User.objects.filter(Q(organization=here) | Q(memberships__organization=here))
        return people.filter(is_active=True).distinct().order_by("username")


class ArticleViewSet(viewsets.ReadOnlyModelViewSet):
    """The help center's articles. Internal pages of the wiki are not here."""

    queryset = Page.objects.none()
    serializer_class = ArticleSerializer
    permission_classes = [IsStaff]

    def get_queryset(self):
        own = Page.objects.for_org(self.request.organization)
        public = own.filter(is_published_to_help_center=True)
        return public.select_related("space").order_by("title", "pk")


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                "kind", OpenApiTypes.STR, OpenApiParameter.QUERY, description="Slug of a kind."
            )
        ]
    )
)
class ItemViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Item.objects.none()
    serializer_class = ItemSerializer
    permission_classes = [IsStaff]

    def get_queryset(self):
        own = Item.objects.for_org(self.request.organization)
        if kind := self.request.query_params.get("kind"):
            own = own.filter(kind__slug=kind)
        return own.select_related("kind", "owner", "department").order_by("name", "pk")


class ProjectViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = Project.objects.none()
    serializer_class = ProjectSerializer
    permission_classes = [IsStaff]

    def get_queryset(self):
        own = Project.objects.for_org(self.request.organization)
        return own.select_related("lead", "department").order_by("key")


@extend_schema_view(
    list=extend_schema(
        parameters=[
            OpenApiParameter(
                "project", OpenApiTypes.STR, OpenApiParameter.QUERY, description="Key of a project."
            ),
            OpenApiParameter(
                "status",
                OpenApiTypes.STR,
                OpenApiParameter.QUERY,
                enum=[value for value, _ in Column.CATEGORY_CHOICES],
            ),
        ]
    )
)
class IssueViewSet(viewsets.ReadOnlyModelViewSet):
    """The work in projects. What it costs is not here: only some staff may see that."""

    queryset = Issue.objects.none()
    serializer_class = IssueSerializer
    permission_classes = [IsStaff]

    def get_queryset(self):
        issues = Issue.objects.for_org(self.request.organization)
        if key := self.request.query_params.get("project"):
            issues = issues.filter(project__key=key.upper())
        if status := self.request.query_params.get("status"):
            issues = issues.filter(column__category=status)
        related = issues.select_related("project", "column", "sprint", "assignee", "reporter")
        return related.order_by("project__key", "number")
