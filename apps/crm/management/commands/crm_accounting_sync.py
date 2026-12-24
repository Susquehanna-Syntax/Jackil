from django.core.management.base import BaseCommand

from apps.crm.accounting.sync import run


class Command(BaseCommand):
    help = "Send invoices and payments that are waiting to QuickBooks or Xero."

    def handle(self, *args, **options):
        self.stdout.write(f"Sent {run()} to the books.")
