from django.db import migrations, models


class Migration(migrations.Migration):
    """Add display prefix and hash columns; nullable so old rows survive for 0003."""

    dependencies = [
        ("api", "0002_webhookdelivery"),
    ]

    operations = [
        migrations.AddField(
            model_name="apikey",
            name="prefix",
            field=models.CharField(blank=True, default="", max_length=12),
        ),
        migrations.AddField(
            model_name="apikey",
            name="key_hash",
            field=models.CharField(blank=True, max_length=80, null=True, unique=True),
        ),
    ]
