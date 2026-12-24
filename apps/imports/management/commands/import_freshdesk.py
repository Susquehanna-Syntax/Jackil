from apps.imports.helpdesks.command import HelpdeskCommand
from apps.imports.helpdesks.freshdesk import Client


class Command(HelpdeskCommand):
    help = "Import the tickets of a Freshdesk, with the key in FRESHDESK_API_KEY."
    client_class = Client
