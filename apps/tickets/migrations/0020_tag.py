import django.db.models.functions
from django.db import migrations, models


class Migration(migrations.Migration):
    """Tag, and the ticket's tags under a temporary name: the old text column
    is called ``tags`` until 0022 has replaced it."""

    dependencies = [("tickets", "0019_ticket_status_changed_at")]

    operations = [
        migrations.CreateModel(
            name="Tag",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("name", models.CharField(max_length=255)),
            ],
            options={
                "ordering": ["name"],
                "constraints": [
                    models.UniqueConstraint(
                        django.db.models.functions.Lower("name"), name="tag_name_unique_ci"
                    ),
                ],
            },
        ),
        migrations.AddField(
            model_name="ticket",
            name="labels",
            field=models.ManyToManyField(blank=True, to="tickets.tag"),
        ),
    ]
