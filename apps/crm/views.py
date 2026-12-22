from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import redirect, render

from apps.accounts.models import User
from apps.tenancy.access import staff_of
from apps.tenancy.addresses import path_in
from apps.tenancy.models import Organization
from apps.tickets.models import Ticket
from apps.tickets.services import CLOSED_STATUSES

from .access import (
    can_add_companies,
    companies,
    company_or_404,
    contact_or_404,
    contacts,
    crm_page,
    status_filter,
)
from .forms import CompanyForm, ContactForm
from .models import CompanyProfile, ContactProfile

RECENT = 10


@crm_page
def company_list(request):
    rows = companies(request).select_related("crm__account_owner").order_by("name")
    status, owner = request.GET.get("status", ""), request.GET.get("owner", "")
    query = request.GET.get("q", "").strip()
    if status in dict(CompanyProfile.STATUS_CHOICES):
        rows = rows.filter(status_filter(status))
    if owner.isdecimal():
        rows = rows.filter(crm__account_owner=owner)
    if query:
        rows = rows.filter(Q(name__icontains=query) | Q(crm__industry__icontains=query))
    page = Paginator(rows, 50).get_page(request.GET.get("page"))
    waiting = dict(
        Ticket.objects.filter(organization__in=[org.pk for org in page])
        .exclude(status__in=CLOSED_STATUSES)
        .order_by()
        .values_list("organization")
        .annotate(Count("pk"))
    )
    for org in page:
        org.profile = getattr(org, "crm", None) or CompanyProfile(status="client")
        org.open_tickets = waiting.get(org.pk, 0)
    owners = User.objects.filter(crm_companies__organization__in=companies(request))
    return render(
        request,
        "crm/company_list.html",
        {
            "page": page,
            "statuses": CompanyProfile.STATUS_CHOICES,
            "owners": owners.distinct().order_by("username"),
            "status": status,
            "owner": owner,
            "q": query,
            "can_add": can_add_companies(request),
        },
    )


@crm_page
def company_create(request):
    if not can_add_companies(request):
        raise PermissionDenied
    form = CompanyForm(
        request.POST or None, user=request.user, can_rename=True, staff_in=Organization.default()
    )
    if form.is_valid():
        organization = form.save().organization
        messages.success(request, f"{organization.name} added.")
        return redirect("crm:company_detail", organization.slug)
    context = {"form": form, "title": "New company"}
    return render(request, "crm/form.html", context)


@crm_page
def company_edit(request, slug):
    organization = company_or_404(request, slug)
    form = CompanyForm(
        request.POST or None,
        instance=CompanyProfile.of(organization),
        user=request.user,
        can_rename=can_add_companies(request),
        staff_in=organization,
    )
    if form.is_valid():
        form.save()
        messages.success(request, "Company saved.")
        return redirect("crm:company_detail", slug)
    context = {"form": form, "title": f"Edit {organization.name}", "company": organization}
    return render(request, "crm/form.html", context)


def _recent(request, tickets):
    """The latest of *tickets*, each with its address in its own organization."""
    rows = list(tickets.select_related("organization").order_by("-created_at")[:RECENT])
    for ticket in rows:
        ticket.address = path_in(
            request, ticket.organization, "tickets:ticket_detail", pk=ticket.pk
        )
    return rows


@crm_page
def company_detail(request, slug):
    organization = company_or_404(request, slug)
    people = contacts(request).filter(organization=organization, is_active=True)
    people = people.select_related("crm_contact")
    return render(
        request,
        "crm/company_detail.html",
        {
            "company": organization,
            "profile": CompanyProfile.of(organization),
            "contacts": people.order_by("-crm_contact__primary", "first_name", "username"),
            "tickets": _recent(request, Ticket.objects.for_org(organization)),
            "team": staff_of(organization).order_by("username"),
        },
    )


@crm_page
def contact_create(request, slug):
    organization = company_or_404(request, slug)
    person = ContactProfile(user=User(organization=organization, role="customer"))
    form = ContactForm(request.POST or None, instance=person, user=request.user, may_readdress=True)
    if form.is_valid():
        profile = form.save()
        messages.success(request, f"{profile.user.get_full_name()} added.")
        return redirect("crm:company_detail", slug)
    context = {"form": form, "title": f"New contact at {organization.name}"}
    return render(request, "crm/form.html", context | {"company": organization})


@crm_page
def contact_edit(request, pk):
    person = contact_or_404(request, pk)
    form = ContactForm(
        request.POST or None,
        instance=ContactProfile.of(person),
        user=request.user,
        may_readdress=can_add_companies(request),
    )
    if form.is_valid():
        form.save()
        messages.success(request, "Contact saved.")
        return redirect("crm:contact_detail", pk)
    title = f"Edit {person.get_full_name() or person.username}"
    context = {"form": form, "title": title, "company": person.organization}
    return render(request, "crm/form.html", context)


@crm_page
def contact_detail(request, pk):
    person = contact_or_404(request, pk)
    theirs = Ticket.objects.for_org(person.organization).filter(created_by=person)
    return render(
        request,
        "crm/contact_detail.html",
        {
            "person": person,
            "company": person.organization,
            "profile": ContactProfile.of(person),
            "tickets": _recent(request, theirs),
        },
    )
