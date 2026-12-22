"""Keeping the client's books in QuickBooks Online or Xero up to date.

``queue`` writes down what has to be sent, in the transaction that changed it.
``sync`` sends it from the scheduler. ``qbo`` and ``xero`` know the two services.
Nothing is ever read back from the books into Jackil.
"""

from .qbo import QuickBooks
from .xero import Xero

PROVIDERS = {client.provider: client for client in (QuickBooks, Xero)}


def client_for(connection):
    return PROVIDERS[connection.provider](connection)
