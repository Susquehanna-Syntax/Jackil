"""Logged time in the REST API (#56). Read only; ``apps.api.urls`` adds it when
time tracking is installed."""

from drf_spectacular.utils import extend_schema
from rest_framework import serializers, viewsets

from apps.api.views import IsStaff

from .models import TimeEntry
from .reports import finished


class TimeEntrySerializer(serializers.ModelSerializer):
    user = serializers.CharField(source="user.username", read_only=True)
    amount = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)

    class Meta:
        model = TimeEntry
        fields = [
            "id",
            "ticket",
            "user",
            "entry_date",
            "minutes",
            "billable",
            "hourly_rate",
            "amount",
            "note",
            "created_at",
        ]


class TimeFilterSerializer(serializers.Serializer):
    """What the list can be narrowed to; both days are included."""

    ticket = serializers.IntegerField(required=False)
    start = serializers.DateField(required=False)
    end = serializers.DateField(required=False)


@extend_schema(parameters=[TimeFilterSerializer])
class TimeEntryViewSet(viewsets.ReadOnlyModelViewSet):
    """Finished time entries on the organization's tickets, the newest first."""

    queryset = TimeEntry.objects.none()
    serializer_class = TimeEntrySerializer
    permission_classes = [IsStaff]

    def get_queryset(self):
        entries = finished().filter(ticket__organization=self.request.organization)
        if self.action == "list":
            entries = self._narrowed(entries)
        return entries.select_related("user").order_by("-entry_date", "-pk")

    def _narrowed(self, entries):
        asked = TimeFilterSerializer(data=self.request.query_params)
        asked.is_valid(raise_exception=True)
        lookups = {"ticket": "ticket", "start": "entry_date__gte", "end": "entry_date__lte"}
        return entries.filter(
            **{lookups[name]: value for name, value in asked.validated_data.items()}
        )
