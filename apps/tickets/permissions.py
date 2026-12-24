from apps.tenancy.access import in_organization


def can_view_ticket(user, ticket):
    """Customers see their own tickets and those they are asked to approve;
    staff every ticket of the organizations they work in."""
    if not in_organization(user, ticket.organization_id):
        return False
    if user.role in ("admin", "agent"):
        return True
    return ticket.created_by_id == user.id or is_asked_to_approve(user, ticket)


def is_asked_to_approve(user, ticket):
    """Whether this customer was chosen as an approver, and the ticket waits for
    their answer or has it. Reading it is all this allows."""
    return (
        user.approves_in_id == ticket.organization_id
        and ticket.approvals.filter(
            approver=user, status__in=("pending", "approved", "rejected")
        ).exists()
    )


def can_reply(user, ticket):
    """Staff and the requester. An approver answers with a decision instead."""
    return is_staff(user) or ticket.created_by_id == user.id


def can_edit_ticket(user, ticket):
    if user.role in ("admin", "agent"):
        return True
    return user.role == "customer" and ticket.created_by_id == user.id


def can_manage_ticket(user):
    return user.role in ("admin", "agent")


def can_assign_ticket(user):
    return user.role in ("admin", "agent")


def can_post_internal(user):
    """Only agents/admins may post internal notes."""
    return user.role in ("admin", "agent")


def is_admin(user):
    return user.role == "admin"


def is_customer(user):
    return user.role == "customer"


def is_staff(user):
    """Agents and admins: everyone who is not a customer in the role model."""
    return user.role in ("admin", "agent")


def can_see_internal(user):
    """Who may see internal notes and system events (same as is_staff, kept
    separate so call sites read as what they mean)."""
    return is_staff(user)


def can_download_attachment(user, attachment):
    """Staff get any attachment; a customer only their own ticket's
    attachments on public messages (or attached to the ticket itself)."""
    if not can_view_ticket(user, attachment.ticket):
        return False
    if is_customer(user) and attachment.message and not attachment.message.is_public:
        return False
    return True


def visible_messages(user, ticket):
    """Return the ticket's messages this user may see, oldest first.

    Customers see only public messages (public replies + outgoing/incoming
    email that is public); agents and admins see everything including notes
    and system events.
    """
    qs = ticket.messages.select_related("author").order_by("created_at")
    if user.role == "customer":
        qs = qs.filter(is_public=True)
    return qs
