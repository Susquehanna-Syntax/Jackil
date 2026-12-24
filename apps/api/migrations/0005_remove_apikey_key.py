from django.db import migrations, models


def assert_all_hashed(apps, schema_editor):
    ApiKey = apps.get_model("api", "ApiKey")
    missing = ApiKey.objects.filter(key_hash__isnull=True).count()
    if missing:
        raise RuntimeError(
            f"{missing} ApiKey row(s) have no key_hash; refusing to drop the raw key column."
        )


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0004_hash_existing_apikeys"),
    ]

    operations = [
        migrations.RunPython(assert_all_hashed, lambda apps, schema_editor: None),
        migrations.RemoveField(
            model_name="apikey",
            name="key",
        ),
        migrations.AlterField(
            model_name="apikey",
            name="key_hash",
            field=models.CharField(max_length=80, unique=True),
        ),
    ]
