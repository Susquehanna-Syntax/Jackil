"""Every policy belongs to an organization (#16). Written by hand: the rows are
settled here, the column becomes required in the next migration."""

from django.db import migrations, models


def settle(apps, schema_editor):
    SLAPolicy = apps.get_model("sla", "SLAPolicy")
    Organization = apps.get_model("tenancy", "Organization")
    own = Organization.objects.filter(is_default=True).first()
    for policy in SLAPolicy.objects.filter(organization=None).select_related("department"):
        if policy.department is not None:
            policy.organization_id = policy.department.organization_id
        else:
            policy.organization = own
            # Without a scope only the default ever covered a ticket.
            policy.active = policy.active and policy.is_default
        policy.save()


def keep_one_default(apps, schema_editor):
    SLAPolicy = apps.get_model("sla", "SLAPolicy")
    defaults = SLAPolicy.objects.filter(is_default=True)
    first = defaults.order_by("-organization__is_default", "pk").first()
    if first is not None:
        defaults.exclude(pk=first.pk).update(is_default=False)


class Migration(migrations.Migration):
    dependencies = [
        ("sla", "0007_sla_policies"),
        ("accounts", "0008_organization_required"),
        ("tenancy", "0002_backfill_default_organization"),
    ]

    operations = [
        migrations.RemoveConstraint(model_name="slapolicy", name="uniq_one_default_sla_policy"),
        migrations.RunPython(settle, keep_one_default),
        migrations.AddConstraint(
            model_name="slapolicy",
            constraint=models.UniqueConstraint(
                fields=["organization"],
                condition=models.Q(is_default=True),
                name="uniq_default_sla_policy_per_organization",
            ),
        ),
    ]
