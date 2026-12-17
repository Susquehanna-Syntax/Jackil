from django.conf import settings
from django.db import migrations

# The issue #16 tenant list: every model the per-app 00NN_organization
# migrations just gave a nullable organization FK.
TENANT_MODELS = [
    ("tickets", "Ticket"),
    ("tickets", "TicketMessage"),
    ("tickets", "Attachment"),
    ("tickets", "TicketRating"),
    ("tickets", "SavedView"),
    ("automation", "AutomationRule"),
    ("automation", "Macro"),
    ("customfields", "CustomField"),
    ("customfields", "RequestForm"),
    ("portals", "Portal"),
    ("inbox", "Inbox"),
    ("sla", "SLATarget"),
    ("sla", "BusinessSchedule"),
    ("accounts", "Department"),
    ("api", "ApiKey"),
    ("api", "Webhook"),
    ("projects", "Project"),
    ("kb", "KBArticle"),
    ("wiki", "Space"),
    ("reports", "Report"),
    ("dashboards", "Dashboard"),
    ("items", "Item"),
    ("items", "ItemKind"),
]


def assign_default_org(apps, schema_editor):
    """Existing data sits in the default org; nothing changes for users."""
    Organization = apps.get_model("tenancy", "Organization")
    org, _ = Organization.objects.get_or_create(
        is_default=True,
        defaults={
            "name": "Default",
            "slug": "default",
            # The prefix this install's tickets already carry (tickets/0014).
            "ticket_key_prefix": settings.TICKET_KEY_PREFIX,
            "is_default": True,
        },
    )
    for app_label, model_name in TENANT_MODELS:
        model = apps.get_model(app_label, model_name)
        model.objects.filter(organization__isnull=True).update(organization=org)


class Migration(migrations.Migration):
    dependencies = [
        ("tenancy", "0001_initial"),
        ("accounts", "0007_organization"),
        ("api", "0006_organization"),
        ("automation", "0003_organization"),
        ("customfields", "0003_organization"),
        ("dashboards", "0002_organization"),
        ("inbox", "0004_organization"),
        ("items", "0005_organization"),
        ("kb", "0003_organization"),
        ("portals", "0004_organization"),
        ("projects", "0002_organization"),
        ("reports", "0002_organization"),
        ("sla", "0005_organization"),
        ("tickets", "0015_organization"),
        ("wiki", "0005_organization"),
    ]

    operations = [
        # Reverse is a no-op on purpose: clearing the FKs belongs to their own
        # apps' migrations, not to un-applying this data step.
        migrations.RunPython(assign_default_org, migrations.RunPython.noop),
    ]
