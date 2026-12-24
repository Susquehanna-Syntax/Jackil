from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("api", "0010_webhook_events")]

    operations = [migrations.RemoveField(model_name="webhook", name="event")]
