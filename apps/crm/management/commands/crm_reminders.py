from django.core.management.base import BaseCommand

from apps.crm.quotes import expire
from apps.crm.reminders import send_reminders


class Command(BaseCommand):
    help = "Remind staff of the CRM follow-ups that are due, and expire old quotes."

    def handle(self, *args, **options):
        self.stdout.write(f"Sent {send_reminders()} reminders.")
        self.stdout.write(f"{expire()} quotes expired.")
