from dataclasses import dataclass, field
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_http_methods, require_POST

from apps.accounts.models import Department, User
from apps.licensing.gates import business_page
from apps.tenancy.access import by_link, staff_of
from apps.tenancy.models import Organization
from apps.ui.live import render_live
from config.features import feature_enabled

from . import permissions
from .approvals import (
    DECISIONS,
    CannotDecide,
    approval_for,
    decide,
    possible_approvers,
    request_approval,
    tickets_to_approve,
)
from .csat_links import read_rating_token
from .duplicates import find_possible_duplicates
from .events import ticket_department_changed
from .family import close_children, open_children
from .filters import filter_tickets, tag_matches
from .models import ACCOUNT_BOUND_KINDS, Attachment, SavedView, Tag, Ticket
from .recipients import clean_addresses, copied_only, join_addresses
from .services import (
    CLOSED_STATUSES,
    AttachmentTooLarge,
    assign_to,
    attachment_response,
    change_status_and_priority,
    post_message,
    rate_ticket,
    record_event,
    record_system_event,
    record_type_change,
    set_assignees,
)

# Both ticket lists page at this size; the staff list used to stop at 50.
TICKETS_PER_PAGE = 50


def dashboard(request):
    if not request.user.is_authenticated:
        return render(
            request,
            "tickets/dashboard_public.html",
            {"allow_registration": settings.ALLOW_REGISTRATION},
        )
    if permissions.is_customer(request.user):
        return redirect("tickets:customer_tickets")
    return dashboard_auth(request)


@login_required
def dashboard_auth(request):
    get_token(request)
    return render(request, "dashboards/dashboard.html")


def page_link(page, number):
    """The querystring for *number* on *page*, keeping the current filters.

    ``partial`` is dropped: a pager link is an ordinary navigation, and the
    live filter only fetches fragments itself.
    """
    params = {**dict(page.request.GET.lists()), "page": [str(number)]}
    params.pop("partial", None)
    return urlencode(params, doseq=True)


def paginate(request, items, page_number, per_page):
    """One page of *items*, with what the pager template needs attached."""
    paginator = Paginator(items, per_page)
    page = paginator.get_page(page_number)
    page.request = request
    return page


def _ticket_or_404(request, pk):
    """The ticket, if it is in the organization the request is working in.

    Another organization's ticket is a 404: a permission message would say that
    it exists.
    """
    return get_object_or_404(Ticket.objects.for_org(request.organization), pk=pk)


def _posted_department(request, departments):
    """The department id from the form, or None for none.

    Raises ValueError for one that is not among *departments*.
    """
    posted = request.POST.get("department")
    if not posted:
        return None
    if posted not in {str(pk) for pk in departments.values_list("pk", flat=True)}:
        raise ValueError("unknown department")
    return int(posted)


def _requester_queryset(organization):
    """Who a ticket in *organization* can be for."""
    if organization is None:
        return User.objects.none()
    member = Q(organization=organization) | Q(memberships__organization=organization)
    return User.objects.filter(member, is_active=True).distinct()


def _posted_requester(request, organization):
    """The requester the form names, or None when it names nobody."""
    posted = request.POST.get("requester")
    if not posted:
        return None
    requester = None
    if posted.isdecimal() and len(posted) < 19:
        requester = _requester_queryset(organization).filter(pk=posted).first()
    if requester is None:
        raise ValueError("Choose a requester from the list.")
    return requester


def _chosen_requester(request):
    """The person to show as chosen when a refused form comes back."""
    try:
        return _posted_requester(request, request.organization)
    except ValueError:
        return None


def _new_contact_requester(request, organization):
    """Create or reuse the customer named by the inline contact fields."""
    name = request.POST.get("new_contact_name", "").strip()
    email = request.POST.get("new_contact_email", "").strip().lower()
    if not email:
        raise ValueError("Enter an email address for the new contact.")
    try:
        validate_email(email)
    except ValidationError:
        raise ValueError("Enter a valid email address for the new contact.") from None

    from apps.inbox.ingest import get_or_create_requester

    requester = get_or_create_requester(email, name, organization=organization)
    if not permissions.is_customer(requester):
        raise ValueError("An agent or admin already uses this email address.")
    if not _requester_queryset(organization).filter(pk=requester.pk).exists():
        raise ValueError("This address cannot be used for a contact here.")
    return requester


@login_required
def customer_tickets(request):
    tickets = (
        Ticket.objects.for_org(request.organization)
        .filter(created_by=request.user)
        .select_related("assigned_to", "department")
        .prefetch_related("assigned_users")
        .order_by("-created_at")
    )

    status = request.GET.get("status")
    search = request.GET.get("search", "").strip()

    if status:
        tickets = tickets.filter(status=status)
    if search:
        tickets = tickets.filter(Q(title__icontains=search) | Q(description__icontains=search))

    ctx = {
        "tickets": paginate(request, tickets, request.GET.get("page"), TICKETS_PER_PAGE),
        "total": tickets.count(),
        "status": status,
        "search": search,
        "to_approve": tickets_to_approve(request.user, request.organization),
    }
    return render(request, "tickets/customer_tickets.html", ctx)


@login_required
def ticket_list(request):
    if permissions.is_customer(request.user):
        return customer_tickets(request)

    tickets = (
        Ticket.objects.for_org(request.organization)
        .select_related("created_by", "assigned_to", "department")
        .prefetch_related("assigned_users")
    )

    params = {
        key: request.GET.get(key, "")
        for key in ("status", "priority", "type", "assigned", "search")
    }
    tickets = filter_tickets(tickets, request.GET, request.user)
    total = tickets.count()

    saved_views = SavedView.objects.filter(
        Q(owner=request.user) | Q(is_shared=True), organization=request.organization
    ).select_related("owner")
    current_query = request.GET.urlencode()

    ctx = {
        "tickets": paginate(request, tickets, request.GET.get("page"), TICKETS_PER_PAGE),
        "total": total,
        **params,
        "saved_views": saved_views,
        "pickable_statuses": Ticket.PICKABLE_STATUSES,
        "priorities": Ticket.PRIORITY_CHOICES,
        "agents": staff_of(request.organization).filter(is_active=True).order_by("username"),
        "current_query": current_query,
    }
    return render_live(request, "tickets/list.html", "tickets/_results.html", ctx)


@login_required
def saved_view_create(request):
    if not permissions.can_manage_ticket(request.user):
        raise PermissionDenied
    if request.method != "POST":
        return redirect("tickets:ticket_list")
    name = request.POST.get("name", "").strip()
    query = request.POST.get("query", "").strip().lstrip("?")
    if name:
        SavedView.objects.create(
            name=name[:80],
            owner=request.user,
            organization=request.organization or Organization.default(),
            query=query[:500],
            # Only admins publish a view to the rest of staff.
            is_shared=bool(request.POST.get("is_shared")) and permissions.is_admin(request.user),
        )
        messages.success(request, f'Saved view "{name}".')
    return redirect(f"{reverse('tickets:ticket_list')}?{query}" if query else "tickets:ticket_list")


@login_required
def saved_view_delete(request, pk):
    if not permissions.can_manage_ticket(request.user):
        raise PermissionDenied
    view = get_object_or_404(SavedView, pk=pk, organization=request.organization)
    # A shared view belongs to staff as a whole, so only admins retire it.
    can_delete = (
        permissions.is_admin(request.user) if view.is_shared else view.owner_id == request.user.id
    )
    if not can_delete:
        raise Http404
    if request.method == "POST":
        view.delete()
        messages.success(request, "View deleted.")
    return redirect("tickets:ticket_list")


def _orphaned_message_ids(messages):
    """Ids of the visible messages that lost their author to an account delete.

    ``author`` is null for a system event or inbound email too, so only this
    thread's own rows can say which ones used to have a person behind them. A
    note that came in by email never named one; its address is shown instead.
    """
    return set(
        messages.filter(author__isnull=True, kind__in=ACCOUNT_BOUND_KINDS)
        .exclude(kind="note", from_email__gt="")
        .values_list("id", flat=True)
    )


def _ticket_detail_context(request, ticket, thread):
    """What anyone who may see the ticket gets on its page."""
    agents = staff_of(request.organization)
    from .models import TicketRating

    rating = TicketRating.objects.filter(ticket=ticket).first()
    from apps.projects.models import Project
    from apps.projects.permissions import can_see_projects

    escalate_projects = (
        Project.objects.for_org(request.organization).filter(is_archived=False).order_by("key")
        if can_see_projects(request.user)
        else []
    )
    return {
        "ticket": ticket,
        "messages_thread": thread,
        "can_edit": permissions.can_edit_ticket(request.user, ticket),
        "can_manage": permissions.can_manage_ticket(request.user),
        "is_watching": permissions.is_staff(request.user)
        and ticket.watchers.filter(pk=request.user.pk).exists(),
        "watcher_count": ticket.watchers.count(),
        "can_assign": permissions.can_assign_ticket(request.user),
        "can_post_internal": permissions.can_post_internal(request.user),
        "can_reply": permissions.can_reply(request.user, ticket),
        "copied_only": ", ".join(copied_only(ticket)) if permissions.is_staff(request.user) else "",
        "agents": agents,
        "orphaned_message_ids": _orphaned_message_ids(thread),
        "rating": rating,
        "escalate_projects": escalate_projects,
        "suggestions": _suggestions(ticket, request.user, request),
        "merged_link": _merged_link(request, ticket),
        "can_rate": feature_enabled("csat")
        and not ticket.merged_into_id
        and request.user.id == ticket.created_by_id
        and ticket.status in ("resolved", "closed"),
    }


def _staff_detail_context(request, ticket):
    """What only staff get on the ticket page, on top of the rest."""
    ctx = {
        "children": ticket.children.select_related("organization"),
        "merged_from": ticket.merged_from.all(),
        "history": ticket.events.select_related("actor"),
        "approvals": ticket.approvals.select_related("approver"),
        "my_approval": approval_for(ticket, request.user),
    }
    if ticket.status not in CLOSED_STATUSES:
        ctx["possible_approvers"] = possible_approvers(ticket)
    if feature_enabled("timetracking"):
        from apps.timetracking.views import ticket_time_context

        ctx.update(ticket_time_context(request.user, ticket))
    if feature_enabled("crm") and not ticket.organization.is_default:
        from apps.crm.access import sees_crm
        from apps.crm.models import CompanyProfile

        if sees_crm(request.user):
            ctx["crm_company"] = CompanyProfile.of(ticket.organization)
    return ctx


def _handle_ticket_post(request, ticket):
    """Take one of the forms on the ticket page. A form that is not theirs to use
    counts as a message, like anything unknown."""
    action = request.POST.get("action", "message")
    can_manage = permissions.can_manage_ticket(request.user)
    if action == "manage" and can_manage:
        question = _ask_about_children(request, ticket, _wanted_status(request))
        if question:
            return question
        _handle_manage(request, ticket)
    elif action == "approve":
        _handle_decision(request, ticket)
    elif action == "request_approval" and can_manage:
        _handle_approval_request(request, ticket)
    elif permissions.can_reply(request.user, ticket):
        _handle_message(request, ticket)
    else:
        messages.error(request, "You can approve or reject this ticket, not reply to it.")
    return redirect("tickets:ticket_detail", pk=ticket.pk)


@login_required
def ticket_detail(request, pk):
    ticket = _ticket_or_404(request, pk)

    if not permissions.can_view_ticket(request.user, ticket):
        messages.error(request, "You do not have permission to view this ticket.")
        return redirect("tickets:dashboard")

    if request.method == "POST":
        return _handle_ticket_post(request, ticket)

    thread = permissions.visible_messages(request.user, ticket).prefetch_related("attachments")
    ctx = _ticket_detail_context(request, ticket, thread)
    if not permissions.can_reply(request.user, ticket):
        # An approver among the customers: what they said, and nobody else's answer.
        ctx["approvals"] = ticket.approvals.filter(approver=request.user)
        ctx["my_approval"] = approval_for(ticket, request.user)
    if permissions.can_manage_ticket(request.user):
        ctx.update(_staff_detail_context(request, ticket))
    return render(request, "tickets/detail.html", ctx)


def _merged_link(request, ticket):
    """The ticket this one went on in, if the reader may know which."""
    target = ticket.merged_into
    if target is None or not permissions.can_view_ticket(request.user, target):
        return None
    if permissions.is_customer(request.user) and not settings.SHOW_MERGED_LINK_TO_CUSTOMERS:
        return None
    return target


@login_required
@require_POST
def ticket_watch(request, pk):
    """Start or stop following a ticket's replies. For staff."""
    ticket = _ticket_or_404(request, pk)
    if not permissions.is_staff(request.user):
        raise PermissionDenied
    if ticket.watchers.filter(pk=request.user.pk).exists():
        ticket.watchers.remove(request.user)
    else:
        ticket.watchers.add(request.user)
    return redirect("tickets:ticket_detail", pk=pk)


def _suggestions(ticket, user, request=None):
    """Articles to read while answering this ticket; empty for a customer.

    A published page carries the absolute help-center URL a reply may quote.
    An internal page has none: the customer could not open it, so it is shown
    for the agent to read and never offered as a link.
    """
    from django.urls import reverse

    from apps.wiki.service import suggest_pages

    pages = suggest_pages(ticket, user)
    for page in pages:
        page.permalink = None
        if request is not None and page.is_published_to_help_center:
            page.permalink = request.build_absolute_uri(reverse("help:article", args=[page.slug]))
    return pages


def _take_recipients(request, ticket, kind):
    """Put the posted CC on the ticket, and return who gets a BCC."""
    bcc = []
    if kind == "reply" and "cc" in request.POST:
        # Before the message: the email goes to who is on the ticket then.
        ticket.cc = join_addresses(clean_addresses(request.POST["cc"]))
    if kind == "reply" and permissions.is_staff(request.user):
        bcc = clean_addresses(request.POST.get("bcc", ""))
    return bcc


def _write_message(request, ticket, body, files, kind, macros, bcc):
    # The message and what its macros do: both or neither.
    with transaction.atomic():
        if body or files:
            post_message(ticket, request.user, body, kind=kind, files=files, bcc=bcc)
            ticket.save(update_fields=["cc", "updated_at"])
        _apply_macros(macros, ticket, request.user)


def _handle_message(request, ticket):
    """Create a reply or internal note from the composer form."""
    if ticket.merged_into_id:
        messages.error(request, "This ticket was merged into another one; write there.")
        return
    body = request.POST.get("body", "").strip()
    files = request.FILES.getlist("attachments")
    kind = request.POST.get("message_kind", "reply")
    # Only agents/admins may post internal notes.
    if kind == "note" and not permissions.can_post_internal(request.user):
        kind = "reply"
    macros = _posted_macros(request)
    if not body and not files and not macros:
        return
    try:
        bcc = _take_recipients(request, ticket, kind)
        _write_message(request, ticket, body, files, kind, macros, bcc)
    except ValidationError as exc:
        messages.error(request, f"Reply not sent. {exc.messages[0]}")
        return
    except AttachmentTooLarge as exc:
        messages.error(request, f"Attachment '{exc.name}' exceeds the size limit.")
        return
    if not body and not files:
        notice = f"Ticket {ticket.display_key} updated."
    else:
        notice = "Internal note added." if kind == "note" else "Reply posted."
    messages.success(request, notice)


def _macros_of(request):
    """The macros this agent can use."""
    from apps.automation.models import Macro

    own = Macro.objects.for_org(request.organization)
    return own.filter(Q(is_shared=True) | Q(created_by=request.user))


def _posted_macros(request):
    """The macros in the message that change the ticket."""
    wanted = [pk for pk in request.POST.getlist("macro") if pk.isdecimal() and len(pk) < 19]
    if (
        not wanted
        or not permissions.can_manage_ticket(request.user)
        or not feature_enabled("automation")
    ):
        return []
    return list(_macros_of(request).filter(pk__in=wanted))


def _apply_macros(macros, ticket, actor):
    from apps.automation.macros import apply_macro

    was_done = ticket.status in CLOSED_STATUSES
    changed = [apply_macro(macro, ticket, actor) for macro in macros]
    if any(changed) and not was_done and ticket.status in CLOSED_STATUSES:
        notify_requester_resolution(ticket, actor)


def _manage_assignees(request, ticket):
    """Apply the manage panel's assignee selection; notify who was added.

    An empty field clears every assignee, so unassignment still works.
    """
    if "assigned_users" not in request.POST:
        return
    actor = request.user
    try:
        ids = [
            int(uid)
            for uid in ",".join(request.POST.getlist("assigned_users")).split(",")
            if uid.strip()
        ]
    except ValueError:
        return
    before = set(ticket.assigned_users.values_list("pk", flat=True))
    # Only people who work in this organization can be added; whoever is already
    # on the ticket may stay.
    after = set(staff_of(request.organization).filter(pk__in=ids).values_list("pk", flat=True))
    after |= before & set(ids)
    set_assignees(ticket, after, actor)


def notify_requester_resolution(ticket, actor):
    """Tell the requester their ticket is done. The acting agent gets nothing;
    they are the one who closed it."""
    from apps.notifications.service import notify

    verb = "Your ticket was closed" if ticket.status == "closed" else "Your ticket was resolved"
    notify(ticket.created_by, f'{verb}: "{ticket.title}"', actor=actor, ticket=ticket)


def _handle_decision(request, ticket):
    """The answer of somebody who was asked to approve the ticket."""
    approval = approval_for(ticket, request.user)
    decision = request.POST.get("decision")
    if decision not in DECISIONS:
        messages.error(request, "Choose whether you approve it.")
        return
    try:
        if approval is None:
            raise CannotDecide("This ticket is not waiting for your approval.")
        decide(approval, request.user, decision, request.POST.get("comment", ""))
    except CannotDecide as exc:
        messages.error(request, str(exc))
        return
    messages.success(request, f"Ticket {ticket.display_key} {decision}.")


def _handle_approval_request(request, ticket):
    chosen = [pk for pk in request.POST.getlist("approvers") if pk.isdecimal() and len(pk) < 19]
    mode = "all" if request.POST.get("approval_mode") == "all" else "any"
    people = possible_approvers(ticket).filter(pk__in=chosen)
    if not people:
        messages.error(request, "Choose who has to approve it.")
        return
    if request_approval(ticket, people, request.user, mode):
        messages.success(request, f"Ticket {ticket.display_key} waits for approval.")
    else:
        messages.error(request, "They were asked already, or the ticket is finished.")


def _wanted_status(request):
    """The status the manage panel asks for. Resolve and Close are one-click
    actions; they win over the status select, which always posts one."""
    if request.POST.get("close"):
        return "closed"
    if request.POST.get("resolve"):
        return "resolved"
    return request.POST.get("status", "")


def _ask_about_children(request, ticket, status):
    """The page that asks what to do with open children, when this change would
    finish their parent. None once it was answered, or if there is no need."""
    if status not in CLOSED_STATUSES or ticket.status in CLOSED_STATUSES:
        return None
    if request.POST.get("override") or request.POST.get("close_children"):
        return None
    children = open_children(ticket)
    if not children:
        return None
    posted = [
        (name, value)
        for name, values in request.POST.lists()
        if name != "csrfmiddlewaretoken"
        for value in values
    ]
    ctx = {"ticket": ticket, "children": children, "posted": posted, "status": status}
    return render(request, "tickets/close_parent.html", ctx)


def _manage_values(request, ticket):
    """The posted status and priority, and why they are refused (or None)."""
    new_status = _wanted_status(request)
    new_priority = request.POST.get("priority", "")
    if new_status and new_status not in dict(ticket.status_options):
        return new_status, new_priority, f"Invalid status: {new_status}"
    if new_priority and new_priority not in dict(Ticket.PRIORITY_CHOICES):
        return new_status, new_priority, f"Invalid priority: {new_priority}"
    return new_status, new_priority, None


def _manage_due_date(request, ticket, actor):
    """Set the due date. The caller saves the ticket."""
    due_raw = request.POST.get("due_at", "").strip()
    new_due = parse_datetime(due_raw) if due_raw else None
    if new_due is not None and timezone.is_naive(new_due):
        new_due = timezone.make_aware(new_due)
    old_due = ticket.due_at
    # The form only shows minutes, so a date that matches to the minute was
    # left alone: keep the seconds the SLA clock set.
    shown_due = old_due.replace(second=0, microsecond=0) if old_due else None
    if new_due != shown_due:
        ticket.due_at = new_due
        record_event(
            ticket,
            actor,
            "due",
            "due_at",
            old_due.isoformat() if old_due else "",
            new_due.isoformat() if new_due else "",
        )


def _handle_manage(request, ticket):
    """Apply assignee / priority / status changes and log system events."""
    actor = request.user
    # The service treats a blank (or absent) value as "no change". Reject bad
    # ones before anything is mutated, so the whole change — assignees and due
    # date included — is a no-op.
    new_status, new_priority, error = _manage_values(request, ticket)
    if error:
        messages.error(request, error)
        return

    _manage_assignees(request, ticket)
    _manage_due_date(request, ticket, actor)

    # The service saves the instance once, so the due-date change above goes
    # in with the status/priority change; it raises ValueError only for values
    # already rejected at the top of this function.
    was_resolved = ticket.status in ("resolved", "closed")
    status_changed, _ = change_status_and_priority(
        ticket, actor, status=new_status, priority=new_priority
    )
    if request.POST.get("close_children") and ticket.status in CLOSED_STATUSES:
        close_children(ticket, actor)
    if status_changed and not was_resolved and new_status in ("resolved", "closed"):
        notify_requester_resolution(ticket, actor)
    messages.success(request, f"Ticket {ticket.display_key} updated.")


@login_required
def attachment_download(request, pk):
    attachment = get_object_or_404(
        Attachment.objects.filter(ticket__organization=request.organization).select_related(
            "ticket", "message"
        ),
        pk=pk,
    )
    # Staff get any attachment; customers only public-message (or ticket-level)
    # ones on tickets they can view.
    if not permissions.can_download_attachment(request.user, attachment):
        raise Http404
    return attachment_response(attachment)


@dataclass
class _CreatePage:
    """The new-ticket page: what it offers, what was posted, what came of checking it."""

    departments: object
    forms: list
    selected_form: object
    ticket_type: str
    title: str = ""
    description: str = ""
    department_id: int | None = None
    requester: object = None
    logged_by: object = None  # the member of staff, when it is for someone else
    source: str = "web"
    cleaned: dict = field(default_factory=dict)  # the form's own fields, checked
    field_values: dict = field(default_factory=dict)  # the same, to show again
    refused: bool = False  # and the person was told why

    @property
    def good_so_far(self):
        return bool(self.title and self.description) and not self.refused


def _read_create_page(request):
    from config.features import feature_enabled

    departments = Department.objects.filter(organization=request.organization)
    forms = []
    selected_form = None
    if feature_enabled("customfields"):
        from apps.customfields.service import active_forms, get_form

        forms = list(active_forms(request.organization))
        form_slug = request.POST.get("form_slug") or request.GET.get("form", "")
        selected_form = get_form(form_slug, request.organization) if form_slug else None

    ticket_type = selected_form.ticket_type if selected_form else "incident"
    if permissions.is_staff(request.user):
        posted_type = request.POST.get("ticket_type")
        if posted_type in dict(Ticket.TYPE_CHOICES):
            ticket_type = posted_type
    return _CreatePage(departments, forms, selected_form, ticket_type)


def _check_create_page(request, page):
    """Take what was posted. Nothing is created unless ``page.good_so_far`` after it."""
    page.title = request.POST.get("title", "").strip()
    page.description = request.POST.get("description", "").strip()
    page.requester = request.user
    try:
        page.department_id = _posted_department(request, page.departments)
    except ValueError:
        messages.error(request, "Pick a department from the list.")
        page.refused = True
    if page.good_so_far and page.selected_form is not None:
        _take_form_fields(request, page)
    # Last, because it can create a contact.
    if page.good_so_far and permissions.is_staff(request.user):
        try:
            _take_requester(request, page)
        except ValueError as exc:
            messages.error(request, str(exc))
            page.refused = True


def _take_form_fields(request, page):
    from apps.customfields.service import clean_field_values

    page.cleaned, errors = clean_field_values(page.selected_form, request.POST)
    for label, message in errors.items():
        messages.error(request, f"{label}: {message}")
    if errors:
        page.refused = True
        page.field_values = page.cleaned


def _take_requester(request, page):
    """Whom staff open the ticket for: a person picked, a new contact, or themselves.
    Raises ValueError when that person cannot be used."""
    requester = _posted_requester(request, request.organization)
    if requester is None and (
        request.POST.get("new_contact_name", "").strip()
        or request.POST.get("new_contact_email", "").strip()
    ):
        requester = _new_contact_requester(request, request.organization)
    page.requester = requester or request.user
    if page.requester.pk != request.user.pk:
        page.logged_by = request.user
    source = request.POST.get("source", "web")
    page.source = source if source in {"web", "phone", "walk_in"} else "web"


def _make_ticket(request, page):
    """Create the ticket, its form's fields and its approval request: all or nothing."""
    from .signals import deferred_ticket_created

    form = page.selected_form
    priority = request.POST.get("priority")
    if permissions.is_customer(request.user) or priority not in dict(Ticket.PRIORITY_CHOICES):
        priority = "medium"

    with transaction.atomic():
        with deferred_ticket_created():
            ticket = Ticket.objects.create(
                title=page.title,
                description=page.description,
                priority=priority,
                ticket_type=page.ticket_type,
                created_by=page.requester,
                logged_by=page.logged_by,
                source=page.source,
                department_id=(form and form.department_id) or page.department_id,
                organization=request.organization or Organization.default(),
            )
            if permissions.is_staff(request.user):
                ticket.tags.set(Tag.from_text(request.POST.get("tags")))
            if form is not None:
                from apps.customfields.service import save_cleaned_values

                save_cleaned_values(ticket, page.cleaned)
        # After the rules for a new ticket, which may ask people too.
        if form is not None and form.approval_required:
            request_approval(ticket, form.approvers.all(), request.user, mode=form.approval_mode)
    return ticket


def _render_create_page(request, page):
    form = page.selected_form
    ctx = {
        "departments": page.departments,
        "request_forms": page.forms,
        "selected_form": form,
        "selected_type": page.ticket_type,
        "form_fields": form.ordered_fields() if form else [],
        "field_values": page.field_values,
        "chosen_requester": _chosen_requester(request)
        if permissions.is_staff(request.user)
        else None,
        "selected_source": request.POST.get("source", "web"),
        "new_contact_name": request.POST.get("new_contact_name", ""),
        "new_contact_email": request.POST.get("new_contact_email", ""),
        # The Help center's "Open a ticket about ..." carries the search over.
        "prefill_title": (request.POST.get("title") or request.GET.get("title") or "")[:200],
        "prefill_description": request.POST.get("description", ""),
    }
    return render(request, "tickets/create.html", ctx, status=400 if page.refused else 200)


@login_required
def ticket_create(request):
    page = _read_create_page(request)
    if request.method == "POST":
        _check_create_page(request, page)
        if page.good_so_far:
            ticket = _make_ticket(request, page)
            messages.success(request, f"Ticket {ticket.display_key} created successfully.")
            return redirect("tickets:ticket_detail", pk=ticket.pk)
        if not page.refused:
            messages.error(request, "Title and description are required.")
    return _render_create_page(request, page)


@dataclass
class _StaffEdit:
    """What staff changed on the edit page, once every value was checked."""

    status: str
    priority: str
    ticket_type: str
    department_id: int | None
    new_requester: object  # None when it stays who it was


def _edit_error(request, ticket, departments, message):
    messages.error(request, message)
    return _render_edit_page(ticket, departments, request, status=400)


def _read_staff_edit(request, ticket, departments):
    """The edit, or else the page to answer with: ``(edit, None)`` or ``(None, page)``.
    The ticket is not touched."""
    status = request.POST.get("status", ticket.status)
    priority = request.POST.get("priority", ticket.priority)
    ticket_type = request.POST.get("ticket_type", ticket.ticket_type)
    if status not in dict(ticket.status_options):
        return None, _edit_error(request, ticket, departments, f"Invalid status: {status}")
    question = _ask_about_children(request, ticket, status)
    if question:
        return None, question
    if priority not in dict(Ticket.PRIORITY_CHOICES):
        return None, _edit_error(request, ticket, departments, f"Invalid priority: {priority}")
    if ticket_type not in dict(Ticket.TYPE_CHOICES):
        return None, _edit_error(
            request, ticket, departments, f"Invalid ticket type: {ticket_type}"
        )
    try:
        department_id = _posted_department(request, departments)
    except ValueError:
        return None, _edit_error(request, ticket, departments, "Pick a department from the list.")
    new_requester = None
    # The current one may have left since, which is no reason to refuse the edit.
    if request.POST.get("requester") != str(ticket.created_by_id):
        try:
            new_requester = _posted_requester(request, request.organization)
        except ValueError as exc:
            return None, _edit_error(request, ticket, departments, str(exc))
    return _StaffEdit(status, priority, ticket_type, department_id, new_requester), None


def _apply_staff_edit(request, ticket, title, desc, edit):
    """Write the edit, with its history. Who hears of it is up to the signals."""
    old_requester = ticket.created_by
    old_type = ticket.ticket_type
    old_department = ticket.department_id
    ticket.title = title
    ticket.description = desc
    ticket.ticket_type = edit.ticket_type
    ticket.department_id = edit.department_id
    if edit.new_requester:
        ticket.created_by = edit.new_requester
        # The address the ticket came from is the old requester's: replies went there.
        ticket.requester_email = ""
    # Before the save below, whose signals run rules that read the tags.
    ticket.tags.set(Tag.from_text(request.POST.get("tags")))

    # Saves the instance (so the assignments above go in too), records
    # the change events and sends the status/priority signals.
    change_status_and_priority(ticket, request.user, status=edit.status, priority=edit.priority)
    record_type_change(ticket, request.user, old_type)
    if request.POST.get("close_children") and ticket.status in CLOSED_STATUSES:
        close_children(ticket, request.user)
    if edit.new_requester:
        record_system_event(
            ticket,
            request.user,
            f"Requester changed from {old_requester} to {edit.new_requester}",
        )
    if ticket.department_id != old_department:
        ticket_department_changed.send(sender=Ticket, ticket=ticket, actor=request.user)


@login_required
def ticket_edit(request, pk):
    ticket = _ticket_or_404(request, pk)

    if not permissions.can_edit_ticket(request.user, ticket):
        messages.error(request, "You do not have permission to edit this ticket.")
        return redirect("tickets:ticket_detail", pk=pk)

    departments = Department.objects.filter(organization=request.organization)

    if request.method == "POST":
        title = request.POST.get("title", ticket.title)
        desc = request.POST.get("description", ticket.description)
        if permissions.is_staff(request.user):
            edit, answer = _read_staff_edit(request, ticket, departments)
            if edit is None:
                return answer
            _apply_staff_edit(request, ticket, title, desc, edit)
        else:
            ticket.title = title
            ticket.description = desc
            ticket.save()

        messages.success(request, f"Ticket {ticket.display_key} updated successfully.")
        return redirect("tickets:ticket_detail", pk=pk)

    return _render_edit_page(ticket, departments, request)


def _render_edit_page(ticket, departments, request, status=200):
    return render(
        request,
        "tickets/edit.html",
        {"ticket": ticket, "departments": departments},
        status=status,
    )


@login_required
def ticket_assign(request, pk):
    ticket = _ticket_or_404(request, pk)

    if not permissions.can_assign_ticket(request.user):
        messages.error(request, "You do not have permission to assign this ticket.")
        return redirect("tickets:ticket_detail", pk=pk)

    if request.method == "POST":
        user_id = request.POST.get("user_id")
        agents = staff_of(request.organization)
        # assigned_users is what the header and the lists render; assigned_to
        # stays as the lead for filters, SLA and load reports. Assigning moves
        # the whole assignment to the new agent; unassigning clears both.
        if user_id:
            target = get_object_or_404(agents, pk=user_id)
            assign_to(ticket, target, request.user)
            messages.success(
                request,
                f"Ticket {ticket.display_key} assigned to {target.get_full_name() or target.username}.",
            )
        else:
            previous = ticket.assigned_to
            ticket.assigned_to = None
            ticket.save(update_fields=["assigned_to"])
            ticket.assigned_users.clear()
            if previous:
                record_event(ticket, request.user, "assignee", "assigned_to", previous.username, "")
            messages.success(request, f"Ticket {ticket.display_key} unassigned.")
        return redirect("tickets:ticket_detail", pk=pk)

    agents = staff_of(request.organization)
    ctx = {"ticket": ticket, "agents": agents}
    return render(request, "tickets/assign.html", ctx)


@login_required
def ticket_duplicates(request):
    """Open tickets that look like the one being written, as a hint."""
    requester = request.user
    if permissions.is_staff(request.user) and request.GET.get("requester", "").isdecimal():
        people = _requester_queryset(request.organization)
        requester = get_object_or_404(people, pk=request.GET["requester"])
    found = find_possible_duplicates(
        requester, request.GET.get("title", "")[:255], request.organization
    )
    return JsonResponse(
        {
            "tickets": [
                {
                    "id": ticket.pk,
                    "key": ticket.display_key,
                    "title": ticket.title,
                    "url": reverse("tickets:ticket_detail", args=[ticket.pk]),
                }
                for ticket in found
            ]
        }
    )


@login_required
def user_search(request):
    # The default is the assignee picker: staff accounts only, and only for staff.
    # ?requester=1 finds anyone in the organization a ticket can be for.
    if not permissions.can_manage_ticket(request.user):
        raise PermissionDenied
    query = request.GET.get("q", "").strip()
    if request.GET.get("requester") == "1":
        users = _requester_queryset(request.organization)
    else:
        users = staff_of(request.organization)

    if query:
        users = users.filter(
            Q(username__icontains=query)
            | Q(first_name__icontains=query)
            | Q(last_name__icontains=query)
            | Q(email__icontains=query)
        )

    users = users.values(
        "pk", "username", "first_name", "last_name", "email", "role", "avatar_color", "department"
    )
    # There can be thousands of customers; the picker asks again as you type.
    result = list(users.order_by("username")[:20] if "requester" in request.GET else users)
    return JsonResponse({"users": result})


@by_link
@require_http_methods(["GET", "POST"])
def ticket_rate_link(request, token):
    """Rate from the email, without an account: the signed link is the permission.
    Opening it only asks, because mail scanners open every link."""

    def page(status=200, **context):
        answer = render(request, "tickets/rate_link.html", context, status=status)
        answer["Referrer-Policy"] = "same-origin"
        return answer

    if not feature_enabled("csat"):
        return page(message="Ratings are not being collected.")
    try:
        pk, score = read_rating_token(token)
    except signing.BadSignature:
        return page(400, message="This link is not valid any more.")
    # In whatever organization a signed-in reader happens to be.
    ticket = Ticket.objects.filter(pk=pk).first()
    if ticket is None:
        return page(400, message="This link is not valid any more.")
    if ticket.status not in CLOSED_STATUSES:
        return page(message="This ticket is open again. You can rate it once it is resolved.")
    if request.method == "GET":
        return page(score=score)
    rate_ticket(ticket, score)
    return page(message="Thank you for your rating.", done=True)


@login_required
def ticket_rate(request, pk):
    """Customer rates a resolved/closed ticket (CSAT)."""
    ticket = _ticket_or_404(request, pk)
    if ticket.created_by_id != request.user.id or ticket.status not in ("resolved", "closed"):
        return redirect("tickets:ticket_detail", pk=pk)
    if not feature_enabled("csat"):
        messages.info(request, "Ratings are not being collected.")
        return redirect("tickets:ticket_detail", pk=pk)
    if request.method == "POST":
        try:
            score = int(request.POST.get("score", "0"))
        except ValueError:
            score = 0
        if 1 <= score <= 5:
            rate_ticket(ticket, score, comment=request.POST.get("comment", "").strip())
            messages.success(request, "Thanks for your feedback!")
    return redirect("tickets:ticket_detail", pk=pk)


@login_required
def ticket_export(request):
    """Export tickets as CSV (staff only)."""
    import csv

    from django.http import HttpResponse

    if not permissions.is_staff(request.user):
        return redirect("tickets:dashboard")
    gated = business_page(request, "csv_export", what="CSV export")
    if gated is not None:
        return gated

    from apps.reports.csvsafe import safe_cell as safe

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="jackil-tickets.csv"'
    writer = csv.writer(response)
    writer.writerow(
        [
            "ID",
            "Title",
            "Status",
            "Priority",
            "Source",
            "Created by",
            "Requester email",
            "Assigned to",
            "Department",
            "Tags",
            "Created",
            "Resolution due",
            "Closed",
        ]
    )
    tickets = Ticket.objects.for_org(request.organization)
    tickets = tickets.select_related("created_by", "assigned_to", "department")
    for t in tickets.prefetch_related("tags"):
        writer.writerow(
            [
                safe(t.id),
                safe(t.title),
                safe(t.get_status_display()),
                safe(t.get_priority_display()),
                safe(t.source),
                safe(t.creator_display()),
                safe(t.requester_email),
                safe(
                    (t.assigned_to.get_full_name() or t.assigned_to.username)
                    if t.assigned_to_id
                    else ""
                ),
                safe(t.department.name if t.department_id else ""),
                safe(t.tag_text),
                t.created_at.strftime("%Y-%m-%d %H:%M") if t.created_at else "",
                t.resolution_due.strftime("%Y-%m-%d %H:%M") if t.resolution_due else "",
                t.closed_at.strftime("%Y-%m-%d %H:%M") if t.closed_at else "",
            ]
        )
    return response


@login_required
def activity_log(request):
    """Recent audit trail across tickets (staff only)."""
    if not permissions.is_staff(request.user):
        return redirect("tickets:dashboard")
    gated = business_page(request, "audit_log", what="Activity log")
    if gated is not None:
        return gated
    from .models import TicketMessage

    events = (
        TicketMessage.objects.filter(kind="system", ticket__organization=request.organization)
        .select_related("author", "ticket")
        .order_by("-created_at")[:100]
    )
    return render(request, "tickets/activity.html", {"events": events})


@login_required
def global_search(request):
    query = request.GET.get("q", "").strip()
    tickets = []
    pages = []
    if query:
        tq = Ticket.objects.for_org(request.organization).select_related(
            "created_by", "assigned_to"
        )
        # Customers only match on public message bodies (never internal notes),
        # so a search term can't reveal the existence/content of a private note.
        if permissions.is_customer(request.user):
            tq = tq.filter(created_by=request.user)
            message_match = Q(messages__body__icontains=query, messages__is_public=True)
        else:
            message_match = Q(messages__body__icontains=query)
        tickets = tq.filter(
            Q(title__icontains=query)
            | Q(description__icontains=query)
            | tag_matches(query)
            | message_match
        ).distinct()[:25]

        from apps.wiki.models import Page

        own_pages = Page.objects.for_org(request.organization)
        pq = Q(title__icontains=query) | Q(summary__icontains=query) | Q(body__icontains=query)
        # Staff search the whole wiki; customers only what the help center shows.
        if permissions.is_customer(request.user):
            pages = own_pages.filter(is_published_to_help_center=True).filter(pq)[:10]
        else:
            pages = own_pages.filter(pq)[:10]

    ctx = {
        "query": query,
        "tickets": tickets,
        "pages": pages,
        "result_count": len(tickets) + len(pages),
    }
    return render(request, "tickets/search.html", ctx)


@login_required
def macro_list(request):
    """Canned responses available to the current agent (for the composer)."""
    if not permissions.is_staff(request.user):
        return JsonResponse({"macros": []})
    from config.features import feature_enabled

    if not feature_enabled("automation"):
        return JsonResponse({"macros": []})
    return JsonResponse({"macros": list(_macros_of(request).values("id", "name", "body"))})


@login_required
def macro_render(request):
    """Render one of the current agent's macros for a ticket they can view."""
    if not permissions.is_staff(request.user):
        raise PermissionDenied
    if request.method != "GET":
        return JsonResponse({"error": "GET required"}, status=405)

    from apps.automation.macros import describe, render_macro

    wanted = [request.GET.get(name, "") for name in ("macro", "ticket")]
    if not all(pk.isdecimal() and len(pk) < 19 for pk in wanted):
        raise Http404
    macro = get_object_or_404(_macros_of(request), pk=wanted[0])
    ticket = _ticket_or_404(request, wanted[1])
    if not permissions.can_view_ticket(request.user, ticket):
        raise PermissionDenied
    body, unknown = render_macro(macro.body, ticket, request.user)
    return JsonResponse({"body": body, "unknown": unknown, "does": describe(macro)})
