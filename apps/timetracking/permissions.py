from apps.tickets.permissions import can_manage_ticket, is_admin


def can_log_time(user, ticket):
    """Customers never log time."""
    return can_manage_ticket(user)


def can_edit_entry(user, entry):
    """Staff only: someone who became a customer cannot touch billed time."""
    return can_manage_ticket(user) and (entry.user_id == user.id or is_admin(user))


def can_run_timer(user, entry):
    """Only the person who started a timer may stop it, even an admin."""
    return entry.user_id == user.id and can_manage_ticket(user)
