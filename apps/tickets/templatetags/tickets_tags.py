"""Name a person on a ticket, or say their account is gone.

``Ticket.creator_display`` handles the model side; these tags give the templates
one spelling for the people on a ticket, with the same placeholder wherever a
deleted account's name used to sit — Jinja renders an unresolved attribute as
empty, so ``{{ ticket.created_by.get_full_name }}`` alone would leave a blank.
"""

from django import template

from apps.tickets.models import DELETED_USER_LABEL

register = template.Library()


@register.simple_tag
def user_display(person):
    """Full name for *person*, or the placeholder when there is no account."""
    if person is None:
        return DELETED_USER_LABEL
    return person.get_full_name() or person.username


@register.simple_tag
def message_author(message, orphaned_ids=()):
    """Who wrote *message*.

    ``author_display`` alone reads "System" for a reply whose author's account
    is gone — the row keeps no other name — so the thread view passes
    ``orphaned_message_ids``, the ids of this ticket's messages that lost one.
    """
    if message.author_id is None and message.id in orphaned_ids:
        return DELETED_USER_LABEL
    return message.author_display
