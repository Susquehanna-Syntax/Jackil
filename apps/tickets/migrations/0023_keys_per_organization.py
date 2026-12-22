from django.db import migrations, models

import apps.tenancy.models


def copy_counters(apps, schema_editor):
    """Every organization that used a prefix goes on counting from where the
    shared counter stood, so no number is ever given twice."""
    Old = apps.get_model("tickets", "OldTicketKeyCounter")
    New = apps.get_model("tickets", "TicketKeyCounter")
    Ticket = apps.get_model("tickets", "Ticket")
    Organization = apps.get_model("tenancy", "Organization")
    default = Organization.objects.filter(is_default=True).values_list("pk", flat=True)
    for counter in Old.objects.all():
        named = Ticket.objects.filter(key__startswith=f"{counter.prefix}-")
        used = set(named.order_by().values_list("organization_id", flat=True).distinct())
        for organization_id in used | set(default):
            New.objects.create(
                organization_id=organization_id,
                prefix=counter.prefix,
                next_number=counter.next_number,
            )


def check_rows(apps, schema_editor):
    """Check the changed rows now: Postgres refuses to change a table, or index
    it, while foreign keys written in the same transaction are still unchecked."""
    schema_editor.connection.check_constraints()


class Migration(migrations.Migration):
    dependencies = [
        ("tenancy", "0004_custom_domain_help"),
        ("tickets", "0022_ticket_tags"),
    ]

    operations = [
        migrations.RenameModel("TicketKeyCounter", "OldTicketKeyCounter"),
        migrations.CreateModel(
            name="TicketKeyCounter",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("prefix", models.CharField(max_length=10)),
                ("next_number", models.PositiveIntegerField(default=1)),
                (
                    "organization",
                    models.ForeignKey(
                        default=apps.tenancy.models.default_organization_id,
                        on_delete=models.deletion.CASCADE,
                        to="tenancy.organization",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("organization", "prefix"),
                        name="uniq_key_counter_organization_prefix",
                    )
                ],
            },
        ),
        migrations.RunPython(copy_counters, migrations.RunPython.noop),
        migrations.RunPython(check_rows, migrations.RunPython.noop),
        migrations.DeleteModel("OldTicketKeyCounter"),
        migrations.AlterField(
            model_name="ticket",
            name="key",
            field=models.CharField(blank=True, editable=False, max_length=32),
        ),
        migrations.AddConstraint(
            model_name="ticket",
            constraint=models.UniqueConstraint(
                fields=("organization", "key"), name="uniq_ticket_organization_key"
            ),
        ),
    ]
