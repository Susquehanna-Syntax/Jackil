"""Placeholders such as ``{{ticket.key}}`` in text people write (issues #50, #51).

A fixed list, never Django's template engine: these texts are typed into a form
and must not reach anything else.
"""

import re

from apps.tenancy.access import staff_of
from apps.tickets.models import Tag, Ticket
from apps.tickets.services import add_assignee, change_status_and_priority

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


#: What a macro can do to a ticket.
ACTION_TYPES = ("set_status", "set_priority", "assign", "add_tag")


def wanted(macro):
    """``{type: value}`` of the macro's actions."""
    rows = macro.actions if isinstance(macro.actions, list) else []
    return {
        row["type"]: row["value"]
        for row in rows
        if isinstance(row, dict) and row.get("type") in ACTION_TYPES and row.get("value")
    }


def _assignee(macro, pk):
    """Who the macro gives tickets to. None once they no longer work there."""
    return staff_of(macro.organization).filter(pk=pk, is_active=True).first()


def describe(macro):
    """What sending it does, in words, for the agent to see before."""
    actions, words = wanted(macro), []
    if "set_status" in actions:
        words.append(f"status {dict(Ticket.STATUS_CHOICES).get(actions['set_status'])}")
    if "set_priority" in actions:
        words.append(f"priority {dict(Ticket.PRIORITY_CHOICES).get(actions['set_priority'])}")
    if "assign" in actions and (person := _assignee(macro, actions["assign"])):
        words.append(f"assign {person.get_full_name() or person.username}")
    if "add_tag" in actions:
        words.append(f"tag {actions['add_tag']}")
    return ", ".join(words)


def apply_macro(macro, ticket, actor):
    """Do what the macro says, as *actor*. Returns whether the status changed."""
    actions = wanted(macro)
    if "add_tag" in actions:
        # First: what the changes below set off can look at the tags.
        ticket.tags.add(*Tag.from_text(actions["add_tag"]))
    if "assign" in actions and (person := _assignee(macro, actions["assign"])):
        add_assignee(ticket, person, actor)
    status_changed, _ = change_status_and_priority(
        ticket, actor, status=actions.get("set_status"), priority=actions.get("set_priority")
    )
    return status_changed
