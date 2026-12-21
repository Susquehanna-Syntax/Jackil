from django.db import migrations


def text_to_tags(apps, schema_editor):
    """Give each ticket the tags its comma-separated text names."""
    Ticket = apps.get_model("tickets", "Ticket")
    Tag = apps.get_model("tickets", "Tag")
    tag_ids = {}
    for pk, text in Ticket.objects.exclude(tags="").values_list("pk", "tags").iterator():
        names = {part.strip().lower()[:255].strip() for part in text.split(",")} - {""}
        for name in names - tag_ids.keys():
            tag_ids[name] = Tag.objects.get_or_create(name=name)[0].pk
        if names:
            Ticket(pk=pk).labels.add(*(tag_ids[name] for name in names))


def tags_to_text(apps, schema_editor):
    Ticket = apps.get_model("tickets", "Ticket")
    for ticket in Ticket.objects.filter(labels__isnull=False).distinct():
        text = ", ".join(ticket.labels.order_by("name").values_list("name", flat=True))
        Ticket.objects.filter(pk=ticket.pk).update(tags=text)


class Migration(migrations.Migration):
    dependencies = [("tickets", "0020_tag")]

    operations = [migrations.RunPython(text_to_tags, tags_to_text)]
