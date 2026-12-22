from apps.imports.helpdesks.command import HelpdeskCommand
from apps.imports.helpdesks.zammad import Client


class Command(HelpdeskCommand):
    help = "Import the tickets of a Zammad, with the key in ZAMMAD_TOKEN."
    client_class = Client
