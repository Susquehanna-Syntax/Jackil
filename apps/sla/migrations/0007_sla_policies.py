# Written by hand (#48): the existing targets join a new Default policy before
# the column becomes required.

import django.db.models.deletion
from django.db import migrations, models


def create_default_policy(apps, schema_editor):
    SLAPolicy = apps.get_model("sla", "SLAPolicy")
    SLATarget = apps.get_model("sla", "SLATarget")

    policy, _ = SLAPolicy.objects.get_or_create(
        is_default=True,
        defaults={"name": "Default", "active": True},
    )
    SLATarget.objects.filter(policy__isnull=True).update(policy=policy)


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0008_organization_required'),
        ('sla', '0006_organization_required'),
        ('tenancy', '0002_backfill_default_organization'),
    ]

    operations = [
        migrations.CreateModel(
            name='SLAPolicy',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=100)),
                ('is_default', models.BooleanField(default=False)),
                ('active', models.BooleanField(default=True)),
                ('warn_at_percent', models.PositiveIntegerField(default=75)),
                ('department', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, to='accounts.department')),
                ('organization', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, to='tenancy.organization')),
                ('schedule', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to='sla.businessschedule')),
            ],
            options={
                'ordering': ['name'],
            },
        ),
        migrations.AddConstraint(
            model_name='slapolicy',
            constraint=models.UniqueConstraint(condition=models.Q(('is_default', True)), fields=('is_default',), name='uniq_one_default_sla_policy'),
        ),
        migrations.AddField(
            model_name='slatarget',
            name='policy',
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, related_name='targets', to='sla.slapolicy'),
        ),
        migrations.RunPython(create_default_policy, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='slatarget',
            name='priority',
            field=models.CharField(choices=[('critical', 'Critical'), ('high', 'High'), ('medium', 'Medium'), ('low', 'Low')], max_length=20),
        ),
        migrations.AddConstraint(
            model_name='slatarget',
            constraint=models.UniqueConstraint(fields=('policy', 'priority'), name='uniq_sla_target_policy_priority'),
        ),
        migrations.AlterField(
            model_name='slatarget',
            name='policy',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='targets', to='sla.slapolicy'),
        ),
    ]
