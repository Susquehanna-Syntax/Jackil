"""Placeholders such as ``{{ticket.key}}`` in text people write (issues #50, #51).

A fixed list, never Django's template engine: these texts are typed into a form
and must not reach anything else.
"""

import re

PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-z_]+\.[a-z_]+)\s*\}\}")


def _of(person, field):
    if person is None:
        return ""
    return person.get_full_name() if field == "full_name" else getattr(person, field)


def _requester_email(ticket, actor):
    return ticket.requester_email or _of(ticket.created_by, "email")


#: name -> (ticket, actor) -> text; "" when the ticket has no such person.
PLACEHOLDERS = {
    "ticket.key": lambda ticket, actor: ticket.display_key,
    "ticket.id": lambda ticket, actor: str(ticket.pk),
    "ticket.title": lambda ticket, actor: ticket.title,
    "requester.first_name": lambda ticket, actor: _of(ticket.created_by, "first_name"),
    "requester.last_name": lambda ticket, actor: _of(ticket.created_by, "last_name"),
    "requester.full_name": lambda ticket, actor: _of(ticket.created_by, "full_name"),
    "requester.email": _requester_email,
    "agent.first_name": lambda ticket, actor: _of(actor, "first_name"),
    "agent.full_name": lambda ticket, actor: _of(actor, "full_name"),
    "department.name": lambda ticket, actor: ticket.department.name if ticket.department else "",
}


def render_macro(text, ticket, actor):
    """Fill in *text* for a ticket. Returns it and the names nobody knows,
    which stay in the text as they were."""
    unknown = []

    def fill(match):
        name = match[1]
        if name in PLACEHOLDERS:
            return PLACEHOLDERS[name](ticket, actor) or ""
        if name not in unknown:
            unknown.append(name)
        return match[0]

    # One pass, so a ticket title that looks like a placeholder stays a title.
    return PLACEHOLDER_RE.sub(fill, text), unknown
