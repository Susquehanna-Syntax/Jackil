import hashlib

from django.db import migrations, models


def hash_existing_keys(apps, schema_editor):
    # Inlined deliberately: this must keep working even if models.ApiKey.hash_key changes.
    ApiKey = apps.get_model("api", "ApiKey")
    for row in ApiKey.objects.exclude(key=""):
        row.key_hash = "sha256$" + hashlib.sha256(row.key.encode()).hexdigest()
        row.prefix = row.key[:8]
        row.key = ""
        row.save()


def unhash_existing_keys(apps, schema_editor):
    # Noop: reversing this migration loses the raw keys by design — they were
    # already erased from the database and cannot be recovered from the hashes.
    return


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0003_apikey_hash_fields"),
    ]

    operations = [
        # Drop the legacy uniqueness first: the step below empties `key` on
        # every row, and several empty values must coexist until 0004 removes
        # the column.
        migrations.AlterField(
            model_name="apikey",
            name="key",
            field=models.CharField(db_index=True, max_length=64),
        ),
        migrations.RunPython(hash_existing_keys, unhash_existing_keys),
    ]
