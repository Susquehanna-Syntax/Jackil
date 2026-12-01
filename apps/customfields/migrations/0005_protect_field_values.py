from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("customfields", "0004_organization_required"),
    ]

    operations = [
        migrations.AlterField(
            model_name="ticketfieldvalue",
            name="field",
            field=models.ForeignKey(
                on_delete=models.deletion.PROTECT, to="customfields.customfield"
            ),
        ),
    ]
