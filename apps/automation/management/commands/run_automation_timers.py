from django.core.management.base import BaseCommand

from apps.automation.engine import run_automation_timers


class Command(BaseCommand):
    help = "Sweep active time-based automation rules and fire them on waiting tickets."

    def handle(self, *args, **options):
        fired = run_automation_timers()
        self.stdout.write(f"Fired {fired} timer rule firing(s).")
