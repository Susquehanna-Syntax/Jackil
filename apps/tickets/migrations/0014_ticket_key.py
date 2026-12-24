from django.conf import settings
from django.db import migrations, models


def backfill_ticket_keys(apps, schema_editor):
    """Number existing tickets "<prefix>-<pk>" and start the counter past
    them, so keys allocated later never collide with backfilled ones."""
    Ticket = apps.get_model("tickets", "Ticket")
    TicketKeyCounter = apps.get_model("tickets", "TicketKeyCounter")
    prefix = settings.TICKET_KEY_PREFIX
    pks = list(Ticket.objects.order_by("pk").values_list("pk", flat=True))
    # "<prefix>-<pk>" is already unique per row, and the unique index is only
    # added after this runs, so one write per row is enough.
    for pk in pks:
        Ticket.objects.filter(pk=pk).update(key=f"{prefix}-{pk}")
    highest = max(pks) if pks else 0
    TicketKeyCounter.objects.update_or_create(
        prefix=prefix, defaults={"next_number": highest + 1}
    )


class Migration(migrations.Migration):
    dependencies = [
        ("tickets", "0013_backfill_assigned_users_from_lead"),
    ]

    operations = [
        migrations.CreateModel(
            name="TicketKeyCounter",
            fields=[
                ("prefix", models.CharField(max_length=10, primary_key=True, serialize=False)),
                ("next_number", models.PositiveIntegerField(default=1)),
            ],
        ),
        migrations.AddField(
            model_name="ticket",
            name="key",
            field=models.CharField(blank=True, editable=False, max_length=32, null=True),
        ),
        migrations.RunPython(backfill_ticket_keys, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="ticket",
            name="key",
            field=models.CharField(blank=True, editable=False, max_length=32, unique=True),
        ),
    ]
