from django.db import migrations, models


def normalise_ticket_values(apps, schema_editor):
    """Rewrite rows whose status/priority fall outside the choices so the
    check constraints below can be added."""
    Ticket = apps.get_model("tickets", "Ticket")
    valid_statuses = ["open", "in_progress", "pending", "resolved", "closed"]
    valid_priorities = ["critical", "high", "medium", "low"]
    Ticket.objects.exclude(status__in=valid_statuses).update(status="open")
    Ticket.objects.exclude(priority__in=valid_priorities).update(priority="medium")


class Migration(migrations.Migration):
    dependencies = [
        ("tickets", "0010_ticket_reply_token"),
    ]

    operations = [
        migrations.RunPython(normalise_ticket_values, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="ticket",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("status__in", ["open", "in_progress", "pending", "resolved", "closed"])
                ),
                name="ticket_status_valid",
            ),
        ),
        migrations.AddConstraint(
            model_name="ticket",
            constraint=models.CheckConstraint(
                condition=models.Q(("priority__in", ["critical", "high", "medium", "low"])),
                name="ticket_priority_valid",
            ),
        ),
    ]
