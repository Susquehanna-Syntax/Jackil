from django.db import models


class ExternalRecord(models.Model):
    """Which object here one row of an external source is, so that importing it
    again finds the same one."""

    organization = models.ForeignKey("tenancy.Organization", on_delete=models.CASCADE)
    source = models.CharField(max_length=20)
    external_id = models.CharField(max_length=100)
    model = models.CharField(max_length=40)
    object_id = models.PositiveBigIntegerField()
    #: False when the object was here before the import found it.
    created = models.BooleanField(default=True)
    #: A directory sync switched this account off, and may switch it on again.
    deactivated = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "source", "external_id", "model"],
                name="uniq_external_record",
            )
        ]

    def __str__(self):
        return f"{self.source}:{self.external_id} ({self.model} {self.object_id})"
