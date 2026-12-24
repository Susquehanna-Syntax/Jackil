from django.db import migrations

STAGES = [
    ("Lead", 10, "open"),
    ("Qualified", 25, "open"),
    ("Proposal", 50, "open"),
    ("Negotiation", 75, "open"),
    ("Won", 100, "won"),
    ("Lost", 0, "lost"),
]


def add(apps, schema_editor):
    if apps.get_model("crm", "Pipeline").objects.exists():
        return  # this step was undone and is run again
    pipeline = apps.get_model("crm", "Pipeline").objects.create(name="Sales", is_default=True)
    apps.get_model("crm", "Stage").objects.bulk_create(
        apps.get_model("crm", "Stage")(
            pipeline=pipeline, name=name, order=order, probability=probability, kind=kind
        )
        for order, (name, probability, kind) in enumerate(STAGES)
    )


class Migration(migrations.Migration):
    dependencies = [("crm", "0003_deals")]
    operations = [migrations.RunPython(add, migrations.RunPython.noop)]
