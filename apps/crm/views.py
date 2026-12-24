import json
from datetime import timedelta
from decimal import Decimal

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.accounts.models import User
from apps.notifications.service import notify
from apps.tenancy.models import Organization
from apps.tickets.models import Ticket
from apps.tickets.services import CLOSED_STATUSES

from . import deals as sales
from .access import (
    activity_or_404,
    can_add_companies,
    can_delete,
    companies,
    company_or_404,
    contact_or_404,
    contacts,
    crm_page,
    deal_or_404,
    deals,
    status_filter,
)
from .accounting.queue import put_company
from .chain import chain
from .company_page import open_tasks, with_addresses
from .forms import ActivityForm, CompanyForm, ContactForm, DealForm, MoveForm
from .models import Activity, CompanyProfile, ContactProfile, Deal, Invoice, Pipeline, Stage
from .tables import DEALS, arrange

RECENT = 10
#: How long the board still shows a deal that was won or lost.
CLOSED_SHOWN = timedelta(days=30)


def _late_money(organizations):
    """organization id -> what it should have paid by now."""
    rows = Invoice.objects.filter(
        organization__in=[org.pk for org in organizations],
        status=Invoice.SENT,
        due_date__lt=timezone.localdate(),
    )
    sums = rows.order_by().values_list("organization")
    return dict(sums.annotate(owed=Sum(F("subtotal") + F("tax") - F("settled"))))


def _companies_of_people(words):
    """The companies where somebody has *words* in their name or email address."""
    named = Q(first_name__icontains=words) | Q(last_name__icontains=words)
    people = User.objects.filter(named | Q(email__icontains=words), role="customer")
    return people.values("organization")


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
        rows = rows.filter(
            Q(name__icontains=query)
            | Q(crm__industry__icontains=query)
            | Q(pk__in=_companies_of_people(query))
        )
    page = Paginator(rows, 50).get_page(request.GET.get("page"))
    waiting = dict(
        Ticket.objects.filter(organization__in=[org.pk for org in page])
        .exclude(status__in=CLOSED_STATUSES)
        .order_by()
        .values_list("organization")
        .annotate(Count("pk"))
    )
    late = _late_money(page)
    primary = {
        card.user.organization_id: card.user
        for card in ContactProfile.objects.filter(
            primary=True, user__is_active=True, user__organization__in=[org.pk for org in page]
        ).select_related("user")
    }
    for org in page:
        org.profile = getattr(org, "crm", None) or CompanyProfile(status="client")
        org.open_tickets = waiting.get(org.pk, 0)
        org.late, org.main_contact = late.get(org.pk), primary.get(org.pk)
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
        with transaction.atomic():
            put_company(form.save().organization)
        messages.success(request, "Company saved.")
        return redirect("crm:company_detail", slug)
    context = {"form": form, "title": f"Edit {organization.name}", "company": organization}
    return render(request, "crm/form.html", context)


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
    theirs = theirs.select_related("organization").order_by("-created_at")
    activities = person.crm_activities.filter(organization=person.organization)
    done = activities.exclude(done_at=None).select_related("contact", "created_by", "owner")
    return render(
        request,
        "crm/contact_detail.html",
        {
            "person": person,
            "company": person.organization,
            "profile": ContactProfile.of(person),
            "tickets": with_addresses(request, theirs[:RECENT]),
            "tasks": open_tasks(activities),
            "activities": done[:RECENT],
        },
    )


def _activity_form(request, activity, title):
    organization, was = activity.organization, activity.owner_id
    adding = activity.pk is None
    if adding:
        # From a contact's page it is about them, unless the form says otherwise.
        wanted = request.GET.get("contact", "")
        about = contacts(request).filter(organization=organization)
        activity.contact = about.filter(pk=wanted).first() if wanted.isdecimal() else None
        wanted = request.GET.get("deal", "")
        theirs = Deal.objects.for_org(organization)
        activity.deal = theirs.filter(pk=wanted).first() if wanted.isdecimal() else None
    form = ActivityForm(request.POST or None, instance=activity, user=request.user)
    if form.is_valid():
        form.save()
        if activity.is_task and activity.owner_id != (None if adding else was):
            link = reverse("crm:company_detail", args=[organization.slug])
            notify(
                activity.owner,
                f"You have a new follow-up: {activity.subject} ({organization.name})",
                actor=request.user,
                organization=organization,
                link=link.removeprefix(request.organization_prefix),
            )
        messages.success(request, "Saved.")
        if activity.deal_id:
            return redirect("crm:deal_detail", activity.deal_id)
        return redirect("crm:company_detail", organization.slug)
    return render(
        request,
        "crm/activity_form.html",
        {
            "form": form,
            "title": title,
            "company": organization,
            "activity": activity,
            "can_delete": not adding and can_delete(request.user, activity),
        },
    )


@crm_page
def activity_log(request, slug):
    activity = Activity(
        organization=company_or_404(request, slug), kind="call", done_at=timezone.now()
    )
    return _activity_form(request, activity, "Log activity")


@crm_page
def follow_up_new(request):
    """Which company it is about. The follow-up itself is written on its page."""
    slug = request.GET.get("company", "")
    if slug:
        return redirect("crm:follow_up_create", company_or_404(request, slug).slug)
    context = {
        "companies": companies(request).order_by("name"),
        "title": "New follow-up",
        "back": "crm:today",
        "back_name": "Today",
    }
    return render(request, "crm/pick_company.html", context)


@crm_page
def follow_up_create(request, slug):
    task = Activity(
        organization=company_or_404(request, slug), kind=Activity.TASK, owner=request.user
    )
    return _activity_form(request, task, "New follow-up")


@crm_page
def activity_edit(request, pk):
    activity = activity_or_404(request, pk)
    return _activity_form(
        request, activity, "Edit follow-up" if activity.is_task else "Edit activity"
    )


@crm_page
@require_POST
def follow_up_done(request, pk):
    """Close a follow-up, or open it again."""
    task = activity_or_404(request, pk)
    if not task.is_task:
        raise Http404
    task.done_at = None if "reopen" in request.POST else timezone.now()
    task.save(update_fields=["done_at", "updated_at"])
    if "list" in request.POST:
        return redirect("crm:today")
    return redirect("crm:company_detail", task.organization.slug)


@crm_page
@require_POST
def activity_delete(request, pk):
    activity = activity_or_404(request, pk)
    if not can_delete(request.user, activity):
        raise PermissionDenied
    activity.delete()
    messages.success(request, "Deleted.")
    return redirect("crm:company_detail", activity.organization.slug)


@crm_page
def pipeline(request):
    pipelines = list(Pipeline.objects.all())
    if not pipelines:
        raise Http404("Every pipeline was deleted.")
    wanted, owner = request.GET.get("pipeline", ""), request.GET.get("owner", "")
    shown = next((one for one in pipelines if str(one.pk) == wanted), pipelines[0])
    here = deals(request).filter(stage__pipeline=shown)
    rows = here.filter(Q(closed_at=None) | Q(closed_at__gte=timezone.now() - CLOSED_SHOWN))
    if owner.isdecimal():
        rows = rows.filter(owner=owner)
    stages = list(shown.stages.all())
    columns = {stage.pk: stage for stage in stages}
    for stage in stages:
        stage.cards, stage.one_time, stage.monthly = [], Decimal(0), Decimal(0)
    for deal in rows.select_related("organization", "owner"):
        stage = columns[deal.stage_id]
        stage.cards.append(deal)
        stage.one_time += deal.amount_one_time
        stage.monthly += deal.amount_monthly
    owners = User.objects.filter(crm_owned_deals__in=here).distinct().order_by("username")
    return render(
        request,
        "crm/pipeline.html",
        {
            "stages": stages,
            "pipelines": pipelines,
            "shown": shown,
            "owners": owners,
            "owner": owner,
            "days": CLOSED_SHOWN.days,
        },
    )


#: ?state= of the list of deals -> its name.
DEAL_STATES = {"": "Open", "won": "Won", "lost": "Lost", "all": "All"}


@crm_page
def deal_list(request):
    state, owner = request.GET.get("state", ""), request.GET.get("owner", "")
    state = state if state in DEAL_STATES else ""
    here = deals(request)
    rows = here if state == "all" else here.filter(stage__kind=state or Stage.OPEN)
    if owner.isdecimal():
        rows = rows.filter(owner=owner)
    rows, context = arrange(request, rows, DEALS)
    rows = rows.select_related("organization", "stage", "owner")
    owners = User.objects.filter(crm_owned_deals__in=here).distinct().order_by("username")
    context |= {
        "page": Paginator(rows, 50).get_page(request.GET.get("page")),
        "states": DEAL_STATES.items(),
        "state": state,
        "owners": owners,
        "owner": owner,
    }
    return render(request, "crm/deal_list.html", context)


@crm_page
def forecast(request):
    rows, total = sales.forecast(deals(request), timezone.localdate())
    return render(request, "crm/forecast.html", {"rows": rows, "total": total})


@crm_page
def deal_create(request, slug=None):
    organization = company_or_404(request, slug) if slug else None
    deal = Deal(organization=organization, owner=request.user)
    form = DealForm(
        request.POST or None, instance=deal, user=request.user, companies=companies(request)
    )
    if form.is_valid():
        deal = form.save()
        messages.success(request, "Deal added.")
        return redirect("crm:deal_detail", deal.pk)
    context = {"form": form, "title": "New deal", "company": organization}
    return render(request, "crm/form.html", context)


@crm_page
def deal_edit(request, pk):
    deal = deal_or_404(request, pk)
    form = DealForm(
        request.POST or None, instance=deal, user=request.user, companies=companies(request)
    )
    if form.is_valid():
        form.save()
        messages.success(request, "Deal saved.")
        return redirect("crm:deal_detail", pk)
    context = {"form": form, "title": "Edit deal", "company": deal.organization}
    return render(request, "crm/form.html", context)


@crm_page
def deal_detail(request, pk):
    deal = deal_or_404(request, pk)
    activities = deal.activities.filter(organization=deal.organization)
    done = activities.exclude(done_at=None).select_related("contact", "created_by", "owner")
    return render(
        request,
        "crm/deal_detail.html",
        {
            "deal": deal,
            "company": deal.organization,
            "chain": chain(deal),
            "quotes": deal.quotes.filter(organization=deal.organization).defer("pdf"),
            "events": deal.events.select_related("actor"),
            "tasks": open_tasks(activities),
            "activities": done,
            "can_delete": can_delete(request.user, deal),
        },
    )


@crm_page
def deal_move(request, pk):
    """From the form, or as JSON from a card dropped on another column."""
    deal = deal_or_404(request, pk)
    dropped = request.content_type == "application/json"
    if dropped:
        try:
            data = json.loads(request.body)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return JsonResponse({"error": "Not a move."}, status=400)
    else:
        data = request.POST or None
    initial = {
        "stage": request.GET.get("stage") or deal.stage_id,
        "lost_reason": deal.lost_reason,
    }
    form = MoveForm(data, initial=initial, deal=deal, user=request.user)
    if dropped:
        if form.is_valid():
            return JsonResponse({"stage": form.cleaned_data["stage"].pk})
        error = " ".join(text for errors in form.errors.values() for text in errors)
        return JsonResponse({"error": error}, status=400)
    if form.is_valid():
        messages.success(request, f"{deal.title} moved to {form.cleaned_data['stage']}.")
        return redirect("crm:deal_detail", pk)
    context = {"form": form, "title": f"Move {deal.title}", "company": deal.organization}
    return render(request, "crm/form.html", context)


@crm_page
@require_POST
def deal_delete(request, pk):
    deal = deal_or_404(request, pk)
    if not can_delete(request.user, deal):
        raise PermissionDenied
    deal.delete()
    messages.success(request, "Deleted.")
    return redirect("crm:company_detail", deal.organization.slug)
