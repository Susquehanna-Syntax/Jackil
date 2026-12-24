import threading
from contextlib import contextmanager

from django.db.models.signals import post_save
from django.dispatch import receiver

from .events import ticket_created
from .models import Ticket

# Per-thread stack of tickets created inside deferred_ticket_created(), sent
# when the outermost one exits. A stack (not a flag) so nested and concurrent
# use can't drop each other's pending tickets.
_state = threading.local()


@contextmanager
def deferred_ticket_created():
    """Hold ``ticket_created`` until the block exits.

    Use around a creation that writes related data after ``Ticket.save()`` —
    request-form answers, for example — so receivers see the finished ticket.
    """
    stack = getattr(_state, "pending", None)
    if stack is None:
        stack = _state.pending = []
    frame = {"tickets": []}
    stack.append(frame)
    try:
        yield
    finally:
        stack.pop()
        collected = frame["tickets"]
        # Hand this frame's tickets to the enclosing one, which sends for them.
        # Only a block unwound by an exception is left unsent: its creation is
        # rolling back, so those tickets will not exist.
        if stack:
            stack[-1]["tickets"].extend(collected)
            collected = []
        else:
            _state.pending = []
    for ticket in collected:
        ticket_created.send(sender=Ticket, ticket=ticket)


@contextmanager
def without_ticket_created():
    """Never send ``ticket_created`` for what is created in the block: a ticket
    from another help desk is not news to anybody."""
    stack = getattr(_state, "pending", None)
    if stack is None:
        stack = _state.pending = []
    stack.append({"tickets": []})
    try:
        yield
    finally:
        stack.pop()


@receiver(post_save, sender=Ticket)
def emit_ticket_created(sender, instance, created, **kwargs):
    if not created:
        return
    stack = getattr(_state, "pending", None)
    if stack:
        # The innermost frame collects; the outermost one sends.
        stack[-1]["tickets"].append(instance)
        return
    ticket_created.send(sender=Ticket, ticket=instance)
