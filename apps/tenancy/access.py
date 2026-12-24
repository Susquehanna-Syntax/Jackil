"""Which organizations a person can work in (issue #16)."""

from django.contrib.auth import get_user_model
from django.db.models import Q

from .models import Organization

STAFF_ROLES = ("agent", "admin")


def by_link(view):
    """Mark a page whose signed link is all the permission it takes. Somebody who
    is signed in elsewhere sees it as a visitor does, not a 404. Outermost."""
    view.by_link = True
    return view


def organizations_for(user):
    """A customer's one home; for staff, their home and every membership. Whoever
    came with an API key is in the key's organization and no other."""
    key_organization_id = getattr(user, "key_organization_id", None)
    if key_organization_id is not None:
        return Organization.objects.filter(pk=key_organization_id)
    home = Q(pk=user.organization_id)
    if user.role not in STAFF_ROLES:
        return Organization.objects.filter(home)
    return Organization.objects.filter(home | Q(memberships__user=user)).distinct()


def in_organization(user, organization_id):
    """May this person see rows of that organization at all?

    The ids are read once per user object, so a list of links does not ask the
    database again for every row.
    """
    if not hasattr(user, "_organization_ids"):
        user._organization_ids = set(organizations_for(user).values_list("pk", flat=True))
    return organization_id in user._organization_ids


def staff_of(organization):
    """Agents and admins who work in *organization*: who a ticket there can go to."""
    member = Q(organization=organization) | Q(memberships__organization=organization)
    return get_user_model().objects.filter(member, role__in=STAFF_ROLES).distinct()


def customers_of(organization):
    """The active customer accounts of *organization*."""
    return get_user_model().objects.filter(
        organization=organization, role="customer", is_active=True
    )


def approvers_of(organization):
    """Who can be asked to approve a ticket there: its active staff, and the
    customers an admin chose for it."""
    staff = staff_of(organization).filter(is_active=True).order_by().values("pk")
    chosen = customers_of(organization).filter(approves_in=organization).values("pk")
    return get_user_model().objects.filter(Q(pk__in=staff) | Q(pk__in=chosen))
