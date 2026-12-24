from django.db import migrations, models

import apps.api.models


def one_to_list(apps, schema_editor):
    for hook in apps.get_model("api", "Webhook").objects.only("pk", "event"):
        hook.events = [hook.event]
        hook.save(update_fields=["events"])


def list_to_one(apps, schema_editor):
    """The old version knows two events; a webhook without either gets updates."""
    for hook in apps.get_model("api", "Webhook").objects.only("pk", "events"):
        created = {"*", "ticket.created"} & set(hook.events)
        hook.event = "ticket.created" if created else "ticket.updated"
        hook.save(update_fields=["event"])


class Migration(migrations.Migration):
    dependencies = [("api", "0009_delivery_url")]

    operations = [
        migrations.AddField(
            model_name="webhook",
            name="events",
            field=models.JSONField(default=apps.api.models.new_ticket_only),
        ),
        migrations.RunPython(one_to_list, list_to_one),
    ]
