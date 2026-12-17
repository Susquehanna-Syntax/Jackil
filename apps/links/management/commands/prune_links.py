"""Prune links whose ends no longer exist."""

from django.core.management.base import BaseCommand

from apps.links.pruning import prune_links, removed_summary


class Command(BaseCommand):
    help = "Delete links that no longer have an object at one of their ends."

    def handle(self, *args, **options):
        removed = prune_links()
        total = sum(removed.values())
        if not total:
            self.stdout.write("No links to remove.")
            return
        self.stdout.write(
            self.style.SUCCESS(f"Removed {total} link{'' if total == 1 else 's'}")
            + f" ({removed_summary(removed)})."
        )
