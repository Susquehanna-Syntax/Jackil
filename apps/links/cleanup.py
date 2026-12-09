"""Keeping DynamicLink rows in step with the objects they point at.

A link end is a (type, id) pair rather than a foreign key, so the database never
notices when one of them goes away. One pre_delete receiver per local type drops
that object's links inside the delete's own transaction.

Once a model has a receiver Django sends pre_delete for every row of it that a
cascade collects, QuerySet.delete() included, so a board takes its cards' links
and a space its pages' without listing them here. What no receiver sees - raw
SQL, rows changed with update(), and Vigil's objects, which have no row here -
is left to :mod:`apps.links.pruning` and the ``prune_links`` command.
"""

from django.db.models.signals import pre_delete

from .models import DynamicLink


def _ends():
    from apps.items.models import Item
    from apps.projects.models import Issue, Project
    from apps.tickets.models import Ticket
    from apps.wiki.models import Page

    return (
        (Ticket, "ticket"),
        (Item, "item"),
        (Page, "page"),
        (Issue, "card"),
        (Project, "project"),
    )


def _dropper(type: str):
    def drop(sender, instance, **kwargs):
        pk = str(instance.pk)
        DynamicLink.objects.filter(source_type=type, source_id=pk).delete()
        DynamicLink.objects.filter(target_type=type, target_id=pk).delete()

    return drop


def connect() -> None:
    """Connect one receiver per local link end. Safe to call more than once."""
    for model, type in _ends():
        pre_delete.connect(
            _dropper(type), sender=model, weak=False, dispatch_uid=f"links.cleanup.{type}"
        )
