import secrets

from django.db import migrations, models

import apps.tickets.models


def backfill_reply_tokens(apps, schema_editor):
    """Give every existing ticket its own token. A field default would be
    evaluated once and shared by every row, which the unique index refuses."""
    Ticket = apps.get_model("tickets", "Ticket")
    for ticket in Ticket.objects.filter(reply_token__isnull=True).only("pk").iterator():
        Ticket.objects.filter(pk=ticket.pk).update(reply_token=secrets.token_hex(8))


class Migration(migrations.Migration):
    dependencies = [
        ("tickets", "0009_ticket_sla_paused_at_ticket_sla_paused_seconds"),
    ]

    operations = [
        migrations.AddField(
            model_name="ticket",
            name="reply_token",
            field=models.CharField(max_length=32, null=True, editable=False),
        ),
        migrations.RunPython(backfill_reply_tokens, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="ticket",
            name="reply_token",
            field=models.CharField(
                default=apps.tickets.models.new_reply_token,
                editable=False,
                max_length=32,
                unique=True,
            ),
        ),
    ]
