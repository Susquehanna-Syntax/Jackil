from django.core.management.base import BaseCommand

from apps.crm.drafts import run
from apps.crm.invoices import remind


class Command(BaseCommand):
    help = "Draft the invoices of contracts that are due, and remind clients of late ones."

    def handle(self, *args, **options):
        self.stdout.write(f"{run()} invoices drafted.")
        self.stdout.write(f"{remind()} clients reminded.")
