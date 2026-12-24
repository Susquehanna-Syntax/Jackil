from django.db import migrations


def join_default_organization(apps, schema_editor):
    """Everyone already here works in the one organization there is."""
    Organization = apps.get_model("tenancy", "Organization")
    User = apps.get_model("accounts", "User")
    default = Organization.objects.filter(is_default=True).first()
    if default is not None:
        User.objects.filter(organization__isnull=True).update(organization=default)


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0009_user_organization"),
        ("tenancy", "0002_backfill_default_organization"),
    ]

    operations = [migrations.RunPython(join_default_organization, migrations.RunPython.noop)]
