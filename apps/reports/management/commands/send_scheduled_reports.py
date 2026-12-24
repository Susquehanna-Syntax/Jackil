from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.reports.schedule import send_due_reports


class Command(BaseCommand):
    help = "Email the reports whose schedule is due. Runs once, for cron."

    def handle(self, *args, **options):
        now = timezone.now()
        sent = send_due_reports(now=now)
        self.stdout.write(self.style.SUCCESS(f"Sent {sent} scheduled report email(s)."))
