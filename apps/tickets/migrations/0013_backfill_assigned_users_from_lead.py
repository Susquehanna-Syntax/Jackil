from django.db import migrations


def copy_leads(apps, schema_editor):
    """Give every ticket with a lead but no assignee a chip for that lead.

    ``ticket_assign`` used to set ``assigned_to`` alone, and the header and the
    lists read only ``assigned_users`` — so those tickets rendered "Unassigned".
    """
    Ticket = apps.get_model("tickets", "Ticket")
    through = Ticket.assigned_users.through
    existing = {(row.ticket_id, row.user_id) for row in through.objects.all()}
    missing = []
    for ticket in Ticket.objects.exclude(assigned_to__isnull=True).only("pk", "assigned_to_id"):
        key = (ticket.pk, ticket.assigned_to_id)
        if key in existing:
            continue
        existing.add(key)
        missing.append(through(ticket_id=ticket.pk, user_id=ticket.assigned_to_id))
    if missing:
        through.objects.bulk_create(missing)


def noop(apps, schema_editor):
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("tickets", "0012_alter_ticket_created_by"),
    ]

    operations = [
        migrations.RunPython(copy_leads, noop),
    ]
