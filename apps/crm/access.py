"""Who sees the CRM, and which companies in it."""

from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.shortcuts import get_object_or_404

from apps.accounts.models import User
from apps.licensing.gates import business_page
from apps.tenancy.access import STAFF_ROLES, in_organization, organizations_for, staff_of
from apps.tenancy.models import Organization

from .models import Activity, ContactProfile, Contract, Deal, Invoice, Quote


def sees_crm(user) -> bool:
    """Staff of the consultancy, which is the default organization. A client's own
    agents and admins are staff as well, but the CRM is what we keep about them."""
    return user.role in STAFF_ROLES and in_organization(user, Organization.default().pk)


def team_of(company):
    """Who of the consultancy works for *company*."""
    return staff_of(company) & staff_of(Organization.default())


def crm_page(view):
    """For the consultancy's staff, and only in SQSY Business."""

    @login_required
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not sees_crm(request.user):
            raise PermissionDenied
        return business_page(request, "crm", what="CRM") or view(request, *args, **kwargs)

    return wrapped


def companies_of(user):
    """What ``companies`` finds, where there is no request to ask."""
    return organizations_for(user).filter(is_default=False)


def companies(request):
    """The client companies this person works for: the organizations they belong
    to, without the default one, which is the consultancy itself."""
    mine = [org.pk for org in request.organizations]
    return Organization.objects.filter(pk__in=mine, is_default=False)


def contacts(request):
    return User.objects.filter(role="customer", organization__in=companies(request))


def company_or_404(request, slug):
    return get_object_or_404(companies(request).select_related("crm"), slug=slug)


def contact_or_404(request, pk):
    return get_object_or_404(contacts(request).select_related("organization"), pk=pk)


def activity_or_404(request, pk):
    rows = Activity.objects.filter(organization__in=companies(request))
    return get_object_or_404(rows.select_related("organization", "owner"), pk=pk)


def deals(request):
    return Deal.objects.filter(organization__in=companies(request))


def deal_or_404(request, pk):
    rows = deals(request).select_related("organization", "stage__pipeline", "owner", "contact")
    return get_object_or_404(rows, pk=pk)


def quotes(request):
    return Quote.objects.filter(organization__in=companies(request))


def quotes_for_client(user):
    """The quotes of their company a client may answer: those written to them, and
    all of them for its primary and billing contacts. Anybody who ever emailed the
    help desk is a customer of the company too, and prices are not theirs to see."""
    if user.role != "customer":
        return Quote.objects.none()
    rows = Quote.objects.for_org(user.organization).exclude(sent_at=None)
    return rows if _signs(user) else rows.filter(contact=user)


def _signs(user):
    """Whether this customer is somebody their company deals with us through."""
    card = ContactProfile.objects.filter(user=user).first()
    return card is not None and (card.primary or card.billing_contact)


def contracts_for_client(user):
    if user.role != "customer" or not _signs(user):
        return Contract.objects.none()
    return Contract.objects.for_org(user.organization).filter(status=Contract.ACTIVE)


def invoices_for_client(user):
    """Never a draft. All of the company's, or the ones that name them."""
    if user.role != "customer":
        return Invoice.objects.none()
    rows = Invoice.objects.for_org(user.organization).exclude(status=Invoice.DRAFT)
    return rows if _signs(user) else rows.filter(contact=user)


def invoices(request):
    return Invoice.objects.filter(organization__in=companies(request))


def invoice_or_404(request, pk):
    rows = invoices(request).select_related("organization", "contact", "created_by", "credit_of")
    return get_object_or_404(rows, pk=pk)


def contracts(request):
    return Contract.objects.filter(organization__in=companies(request))


def contract_or_404(request, pk):
    rows = contracts(request).select_related("organization", "sla_policy", "created_by", "quote")
    return get_object_or_404(rows, pk=pk)


def quote_or_404(request, pk):
    rows = quotes(request).select_related(
        "organization", "contact", "deal", "created_by", "answer", "project"
    )
    return get_object_or_404(rows, pk=pk)


def can_delete(user, row) -> bool:
    """An activity or a deal: whoever added it, or an admin."""
    return user.role == "admin" or row.created_by_id == user.pk


def owner_page(view):
    """For the consultancy's own admins: what they set here is on every quote."""

    @crm_page
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not can_add_companies(request):
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapped


def can_add_companies(request) -> bool:
    """A new company is a new organization, so only the consultancy's admins may add one."""
    return request.user.role == "admin" and sees_crm(request.user)


def status_filter(status):
    wanted = Q(crm__status=status)
    # Without a row it counts as a client, as CompanyProfile.of() says.
    return wanted | Q(crm__isnull=True) if status == "client" else wanted
