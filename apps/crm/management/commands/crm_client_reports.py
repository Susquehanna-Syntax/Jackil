from django.core.management.base import BaseCommand

from apps.crm.client_reports import send_due


class Command(BaseCommand):
    help = "Email the client reports whose day of the month it is."

    def handle(self, *args, **options):
        self.stdout.write(f"Sent {send_due()} client reports.")
