from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("tickets", "0021_backfill_tags")]

    operations = [
        migrations.RemoveField(model_name="ticket", name="tags"),
        migrations.RenameField(model_name="ticket", old_name="labels", new_name="tags"),
    ]
