from apps.tickets.permissions import can_manage_ticket, is_admin


def can_log_time(user, ticket):
    """Customers never log time."""
    return can_manage_ticket(user)


def can_edit_entry(user, entry):
    return entry.user_id == user.id or is_admin(user)
