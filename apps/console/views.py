import json
from itertools import zip_longest
from zoneinfo import available_timezones

from django.contrib import messages
from django.contrib.admin.models import CHANGE, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.automation import outgoing
from apps.inbox import oauth
from apps.inbox.models import Inbox
from apps.tenancy.access import customers_of
from apps.tickets.approvals import tickets_to_approve

from .decorators import admin_required
from .forms import InboxForm


def _own(request, model):
    """The rows of *model* this page may touch: the current organization's."""
    return model.objects.for_org(request.organization)


@admin_required
def settings_home(request):
    ctx = {
        "inbox_count": _own(request, Inbox).count(),
        "active_inbox_count": _own(request, Inbox).filter(active=True).count(),
        "default_inbox": Inbox.get_default(request.organization),
        "section": "home",
    }
    return render(request, "console/settings_home.html", ctx)


@admin_required
def inbox_list(request):
    ctx = {"inboxes": _own(request, Inbox), "section": "email"}
    return render(request, "console/inbox_list.html", ctx)


@admin_required
def inbox_create(request):
    return _inbox_form(request, None)


@admin_required
def inbox_edit(request, pk):
    return _inbox_form(request, get_object_or_404(_own(request, Inbox), pk=pk))


def _inbox_form(request, inbox):
    if request.method == "POST":
        form = InboxForm(request.POST, instance=inbox, organization=request.organization)
        if form.is_valid():
            obj = form.save()
            _enforce_single_default(obj)
            messages.success(request, f"Inbox “{obj.name}” saved.")
            return redirect("console:inbox_list")
    else:
        form = InboxForm(instance=inbox, organization=request.organization)
    ctx = {
        "form": form,
        "inbox": inbox,
        "sign_in_with": [p for p in oauth.PROVIDERS.values() if p.client_id()],
        "section": "email",
    }
    return render(request, "console/inbox_form.html", ctx)


@admin_required
def inbox_delete(request, pk):
    inbox = get_object_or_404(_own(request, Inbox), pk=pk)
    if request.method == "POST":
        name = inbox.name
        inbox.delete()
        messages.success(request, f"Inbox “{name}” deleted.")
        return redirect("console:inbox_list")
    return render(
        request, "console/inbox_confirm_delete.html", {"inbox": inbox, "section": "email"}
    )


def _enforce_single_default(inbox):
    """Only one inbox of an organization may be the default."""
    if inbox.is_default:
        others = Inbox.objects.for_org(inbox.organization).exclude(pk=inbox.pk)
        others.filter(is_default=True).update(is_default=False)


APPROVERS_FOUND = 20


@admin_required
def approver_list(request):
    """The customers who may be asked to approve tickets, and a search for more."""
    customers = customers_of(request.organization)
    query = request.GET.get("q", "").strip()
    found = []
    if query:
        match = Q()
        for field in ("username", "first_name", "last_name", "email"):
            match |= Q(**{f"{field}__icontains": query})
        others = customers.exclude(approves_in=request.organization).filter(match)
        found = others.order_by("username")[:APPROVERS_FOUND]
    ctx = {
        "approvers": customers.filter(approves_in=request.organization).order_by("username"),
        "query": query,
        "found": found,
        "limit": APPROVERS_FOUND,
        "section": "approvers",
    }
    return render(request, "console/approver_list.html", ctx)


@admin_required
@require_POST
def approver_set(request, pk):
    """Make a customer an approver, or no longer one."""
    person = get_object_or_404(customers_of(request.organization), pk=pk)
    chosen = request.POST.get("approver") == "1"
    waiting = 0 if chosen else tickets_to_approve(person, request.organization).count()
    person.approves_in = request.organization if chosen else None
    said = "Made an approver of tickets" if chosen else "No longer an approver of tickets"
    with transaction.atomic():
        person.save(update_fields=["approves_in"])
        LogEntry.objects.create(
            user=request.user,
            content_type=ContentType.objects.get_for_model(person),
            object_id=person.pk,
            object_repr=str(person)[:200],
            action_flag=CHANGE,
            change_message=f"{said} in {request.organization}.",
        )
    name = person.get_full_name() or person.username
    if chosen:
        messages.success(request, f"{name} can be asked to approve tickets now.")
    else:
        messages.success(request, f"{name} is no longer an approver.")
    if waiting:
        messages.error(
            request,
            f"Tickets that still wait for their answer: {waiting}. Ask somebody else there.",
        )
    return redirect("console:approver_list")


@admin_required
def sla_policy_list(request):
    from apps.sla.models import SLAPolicy

    ctx = {
        "policies": _own(request, SLAPolicy).select_related("department"),
        "section": "sla",
    }
    return render(request, "console/sla_policy_list.html", ctx)


@admin_required
def sla_policy_create(request):
    return _sla_policy_form(request, None)


@admin_required
def sla_policy_edit(request, pk):
    from apps.sla.models import SLAPolicy

    return _sla_policy_form(request, get_object_or_404(_own(request, SLAPolicy), pk=pk))


@admin_required
@require_POST
def sla_policy_delete(request, pk):
    from apps.sla.models import SLAPolicy

    policy = get_object_or_404(_own(request, SLAPolicy), pk=pk)
    if policy.is_default:
        messages.error(request, "The default policy cannot be deleted.")
    else:
        policy.delete()
        messages.success(request, f"Policy “{policy.name}” deleted.")
    return redirect("console:sla_policy_list")


def _sla_policy_form(request, policy):
    from apps.sla.models import SLAPolicy
    from apps.sla.service import allowance_usage

    from .forms import sla_policy_form_class

    form_class = sla_policy_form_class()
    if request.method == "POST":
        form = form_class(request.POST, instance=policy, organization=request.organization)
        if form.is_valid():
            # Read first: saving a new default takes the old one's place.
            default = SLAPolicy.default(request.organization)
            with transaction.atomic():
                obj = form.save()
                if policy is None:
                    obj.copy_targets_from(default)
            messages.success(request, f"Policy “{obj.name}” saved.")
            return redirect("console:sla_policy_list")
    else:
        form = form_class(instance=policy, organization=request.organization)
    ctx = {"form": form, "policy": policy, "section": "sla"}
    if policy is not None:
        # As stored: a refused form has already changed the instance.
        stored = SLAPolicy.objects.get(pk=policy.pk)
        ctx["usage"] = allowance_usage(stored, timezone.localdate())
    return render(request, "console/sla_policy_form.html", ctx)


@admin_required
def sla_schedule_list(request):
    from apps.sla.models import BusinessSchedule

    ctx = {
        "schedules": _own(request, BusinessSchedule).prefetch_related("holidays"),
        "section": "sla",
    }
    return render(request, "console/sla_schedule_list.html", ctx)


@admin_required
def sla_schedule_create(request):
    return _sla_schedule_form(request, None)


@admin_required
def sla_schedule_edit(request, pk):
    from apps.sla.models import BusinessSchedule

    schedule = get_object_or_404(_own(request, BusinessSchedule), pk=pk)
    return _sla_schedule_form(request, schedule)


def _sla_schedule_form(request, schedule):
    from .forms import sla_schedule_form_class

    form_class = sla_schedule_form_class()
    if request.method == "POST":
        form = form_class(request.POST, instance=schedule, organization=request.organization)
        if form.is_valid():
            with transaction.atomic():
                form.save()
            messages.success(request, f"Schedule “{form.instance.name}” saved.")
            return redirect("console:sla_schedule_list")
    else:
        form = form_class(instance=schedule, organization=request.organization)
    return render(
        request,
        "console/sla_schedule_form.html",
        {"form": form, "schedule": schedule, "section": "sla"},
    )


@admin_required
@require_POST
def sla_schedule_delete(request, pk):
    from apps.sla.models import BusinessSchedule

    schedule = get_object_or_404(_own(request, BusinessSchedule), pk=pk)
    name = schedule.name
    schedule.delete()
    messages.success(request, f"Schedule “{name}” deleted.")
    return redirect("console:sla_schedule_list")


def _sla_settings_policy(request, pk):
    """The policy the page is about: the one in the address, or the default."""
    from apps.sla.models import SLAPolicy

    if pk:
        return get_object_or_404(_own(request, SLAPolicy), pk=pk)
    return SLAPolicy.default(request.organization)


def _sla_settings_schedule(request, policy):
    """The policy's schedule, or the organization's own; makes one if there is none."""
    from apps.sla.models import BusinessSchedule

    schedule = policy.schedule or BusinessSchedule.active(request.organization)
    if schedule is not None and schedule.organization_id != request.organization.id:
        schedule = BusinessSchedule.active(request.organization)
    if schedule is None:
        schedule = BusinessSchedule.objects.create(
            name="Default schedule", organization=request.organization
        )
    return schedule


def _update_sla_targets(request, targets):
    """Save the posted times of each priority."""
    for target in targets:
        resp = request.POST.get(f"response_{target.priority}")
        reso = request.POST.get(f"resolution_{target.priority}")
        if resp and resp.isdigit():
            target.response_minutes = int(resp)
        if reso and reso.isdigit():
            target.resolution_minutes = int(reso)
        target.active = request.POST.get(f"active_{target.priority}") == "on"
        target.save()


def _update_sla_schedule(request, schedule):
    """Save the posted working hours, days and time zone."""
    schedule.mode = request.POST.get("mode", schedule.mode)
    schedule.workday_start = request.POST.get("workday_start") or schedule.workday_start
    schedule.workday_end = request.POST.get("workday_end") or schedule.workday_end
    selected_days = request.POST.getlist("workdays")
    if selected_days:
        schedule.workdays = ",".join(d for d in selected_days if d.isdigit())
    zone = request.POST.get("timezone", "").strip()
    if zone in available_timezones():
        schedule.timezone = zone
    elif zone:
        messages.error(request, f"Unknown time zone {zone!r}; kept {schedule.timezone}.")
    schedule.save()


def _sla_settings_context(policy, targets, schedule):
    from apps.sla.models import WEEKDAYS, SlaCheckStatus

    return {
        "policy": policy,
        "targets": targets,
        "schedule": schedule,
        "sla_check_status": SlaCheckStatus.get_solo(),
        "weekdays": WEEKDAYS,
        "schedule_days": schedule.workday_set(),
        "timezones": sorted(available_timezones()),
        "section": "sla",
    }


@admin_required
def sla_settings(request, pk=None):
    policy = _sla_settings_policy(request, pk)
    targets = list(policy.targets.all())
    schedule = _sla_settings_schedule(request, policy)

    if request.method == "POST":
        _update_sla_targets(request, targets)
        _update_sla_schedule(request, schedule)
        messages.success(request, "SLA policies updated.")
        if pk:
            return redirect("console:sla_policy_targets", pk=policy.pk)
        return redirect("console:sla_settings")

    ctx = _sla_settings_context(policy, targets, schedule)
    return render(request, "console/sla_settings.html", ctx)


# ── Automation: rules + macros ──────────────────────────────────────────────


@admin_required
def automation_home(request):
    from apps.automation.models import AssignmentGroup, AutomationRule, Macro

    ctx = {
        "rules": _own(request, AutomationRule),
        "groups": _own(request, AssignmentGroup),
        "macros": _own(request, Macro),
        "section": "automation",
    }
    return render(request, "console/automation_home.html", ctx)


@admin_required
def group_create(request):
    return _group_form(request, None)


@admin_required
def group_edit(request, pk):
    from apps.automation.models import AssignmentGroup

    return _group_form(request, get_object_or_404(_own(request, AssignmentGroup), pk=pk))


def _group_form(request, group):
    from .forms import assignment_group_form_class

    GroupForm = assignment_group_form_class()
    if request.method == "POST":
        form = GroupForm(request.POST, instance=group, organization=request.organization)
        if form.is_valid():
            obj = form.save()
            messages.success(request, f"Assignment group “{obj.name}” saved.")
            return redirect("console:automation_home")
    else:
        form = GroupForm(instance=group, organization=request.organization)
    ctx = {"form": form, "group": group, "section": "automation"}
    return render(request, "console/group_form.html", ctx)


@admin_required
def macro_create(request):
    return _macro_form(request, None)


@admin_required
def macro_edit(request, pk):
    from apps.automation.models import Macro

    return _macro_form(request, get_object_or_404(_own(request, Macro), pk=pk))


def _macro_form(request, macro):
    from .forms import macro_form_class

    MacroForm = macro_form_class()
    if request.method == "POST":
        form = MacroForm(request.POST, instance=macro, organization=request.organization)
        if form.is_valid():
            obj = form.save(commit=False)
            if obj.created_by_id is None:
                obj.created_by = request.user
            obj.save()
            messages.success(request, f"Macro “{obj.name}” saved.")
            return redirect("console:automation_home")
    else:
        form = MacroForm(instance=macro, organization=request.organization)
    return render(
        request, "console/macro_form.html", {"form": form, "macro": macro, "section": "automation"}
    )


@admin_required
def macro_delete(request, pk):
    from apps.automation.models import Macro

    macro = get_object_or_404(_own(request, Macro), pk=pk)
    if request.method == "POST":
        macro.delete()
        messages.success(request, "Macro deleted.")
        return redirect("console:automation_home")
    return render(
        request, "console/macro_confirm_delete.html", {"macro": macro, "section": "automation"}
    )


@admin_required
def rule_create(request):
    return _rule_form(request, None)


@admin_required
def rule_edit(request, pk):
    from apps.automation.models import AutomationRule

    return _rule_form(request, get_object_or_404(_own(request, AutomationRule), pk=pk))


def _parse_rule_post(request):
    conditions = []
    fields = request.POST.getlist("cond_field")
    ops = request.POST.getlist("cond_op")
    values = request.POST.getlist("cond_value")
    for f, o, v in zip(fields, ops, values, strict=False):
        if f and v:
            conditions.append({"field": f, "op": o or "eq", "value": v})
    return conditions, _parse_actions(request.POST)


def _parse_actions(post):
    """Each row posts every column, whatever its type uses."""
    names = ("value", "to", "subject", "email_body", "url", "json")
    columns = [post.getlist(f"act_{name}") for name in ("type", *names)]
    actions = []
    for atype, *cells in zip_longest(*columns, fillvalue=""):
        cell = {name: text.strip() for name, text in zip(names, cells, strict=True)}
        if atype == outgoing.EMAIL:
            value = {"to": cell["to"], "subject": cell["subject"], "body": cell["email_body"]}
        elif atype == outgoing.WEBHOOK:
            value = {"url": cell["url"], "body": _json_or_text(cell["json"] or "{}")}
        else:
            value = cells[0]
        if atype and value != "":
            actions.append({"type": atype, "value": value})
    return actions


def _json_or_text(text):
    """JSON, or the text itself so that it can be shown again with the error."""
    try:
        return json.loads(text)
    except ValueError:
        return text


def _action_rows(actions):
    """The stored actions as the form shows them."""
    rows = []
    for action in actions:
        row = {"type": action.get("type"), "value": action.get("value", "")}
        value = row["value"]
        if isinstance(value, dict):
            body = value.get("body")
            row.update(value, value="", email_body=body, json=body)
            if not isinstance(body, str):
                row["json"] = json.dumps(body, indent=2, ensure_ascii=False) if body else ""
        rows.append(row)
    return rows


def _rule_form(request, rule):
    from apps.automation.engine import ACTION_TYPES, CONDITION_FIELDS
    from apps.automation.macros import PLACEHOLDERS
    from apps.automation.models import AssignmentGroup, AutomationRule

    if request.method == "POST":
        conditions, actions = _parse_rule_post(request)
        name = request.POST.get("name", "").strip()
        trigger = request.POST.get("trigger", "on_create")
        is_active = request.POST.get("is_active") == "on"
        order = request.POST.get("order", "0")
        if rule is None:
            rule = AutomationRule(organization=request.organization)
        rule.name = name
        rule.trigger = trigger
        rule.is_active = is_active
        rule.order = int(order) if order.isdigit() else 0
        rule.conditions = conditions
        rule.actions = actions
        every = request.POST.get("repeat_every_hours", "").strip()
        rule.repeat_every_hours = int(every) if every.isdigit() and int(every) > 0 else None
        # Repeating needs an interval; without one the rule fires once.
        rule.repeat = request.POST.get("repeat") == "on" and rule.repeat_every_hours is not None
        problems = [
            f"{action['type']}: {problem}."
            for action in actions
            if action["type"] in outgoing.TYPES
            and (problem := outgoing.problem_with(action["type"], action["value"]))
        ]
        if not name:
            problems.insert(0, "Rule name is required.")
        if not problems:
            rule.save()
            messages.success(request, f"Rule “{rule.name}” saved.")
            return redirect("console:automation_home")
        for problem in problems:
            messages.error(request, problem)
    ctx = {
        "rule": rule,
        "condition_fields": CONDITION_FIELDS,
        "action_types": ACTION_TYPES,
        "action_rows": _action_rows(rule.actions) if rule else [],
        "placeholders": PLACEHOLDERS,
        "triggers": AutomationRule.TRIGGER_CHOICES,
        "groups": _own(request, AssignmentGroup),
        "section": "automation",
    }
    return render(request, "console/rule_form.html", ctx)


@admin_required
def rule_delete(request, pk):
    from apps.automation.models import AutomationRule

    rule = get_object_or_404(_own(request, AutomationRule), pk=pk)
    if request.method == "POST":
        rule.delete()
        messages.success(request, "Rule deleted.")
        return redirect("console:automation_home")
    return render(
        request, "console/rule_confirm_delete.html", {"rule": rule, "section": "automation"}
    )


# ── API keys + webhooks ─────────────────────────────────────────────────────


@admin_required
def api_home(request):
    from apps.api.models import ApiKey, Webhook

    ctx = {
        "keys": _own(request, ApiKey).select_related("user"),
        "webhooks": _own(request, Webhook).defer("secret"),
        "new_key": request.session.pop("new_api_key", None),
        "new_secret": request.session.pop("new_webhook_secret", None),
        "section": "api",
    }
    return render(request, "console/api_home.html", ctx)


@admin_required
def key_create(request):
    from apps.api.models import ApiKey

    if request.method == "POST":
        name = request.POST.get("name", "").strip() or "API key"
        key = ApiKey.objects.create(name=name, user=request.user, organization=request.organization)
        request.session["new_api_key"] = key.raw_key
        messages.success(request, "API key created — copy it now, it won't be shown in full again.")
    return redirect("console:api_home")


@admin_required
def key_delete(request, pk):
    from apps.api.models import ApiKey

    if request.method == "POST":
        get_object_or_404(_own(request, ApiKey), pk=pk).delete()
        messages.success(request, "API key revoked.")
    return redirect("console:api_home")


@admin_required
def webhook_create(request):
    return _webhook_form(request, None)


@admin_required
def webhook_edit(request, pk):
    from apps.api.models import Webhook

    webhook = get_object_or_404(_own(request, Webhook).defer("secret"), pk=pk)
    return _webhook_form(request, webhook)


def _webhook_form(request, webhook):
    from .forms import webhook_form_class

    WebhookForm = webhook_form_class()
    if request.method == "POST":
        form = WebhookForm(request.POST, instance=webhook, organization=request.organization)
        if form.is_valid():
            created = form.instance.pk is None
            saved = form.save()
            if created:
                # Issue #42: the signing secret is shown once, like an API key.
                request.session["new_webhook_secret"] = saved.secret
                messages.success(
                    request, "Webhook created — copy the signing secret now, it is shown once."
                )
            else:
                messages.success(request, "Webhook saved.")
            return redirect("console:api_home")
    else:
        form = WebhookForm(instance=webhook, organization=request.organization)
    return render(
        request, "console/webhook_form.html", {"form": form, "webhook": webhook, "section": "api"}
    )


@admin_required
def webhook_rotate_secret(request, pk):
    """Replace the signing secret and show the new one once (issue #42)."""
    from apps.api.models import Webhook

    if request.method == "POST":
        webhook = get_object_or_404(_own(request, Webhook).defer("secret"), pk=pk)
        webhook.secret = ""  # Webhook.save() mints the replacement token_urlsafe(32)
        webhook.save()
        request.session["new_webhook_secret"] = webhook.secret
        messages.success(request, "Signing secret rotated — copy it now, it is shown once.")
    return redirect("console:api_home")


@admin_required
def webhook_delete(request, pk):
    from apps.api.models import Webhook

    if request.method == "POST":
        get_object_or_404(_own(request, Webhook), pk=pk).delete()
        messages.success(request, "Webhook deleted.")
    return redirect("console:api_home")


# ── Custom fields + request forms ───────────────────────────────────────────


@admin_required
def field_list(request):
    from apps.customfields.models import CustomField, RequestForm

    ctx = {
        "fields": _own(request, CustomField),
        "forms_list": _own(request, RequestForm),
        "section": "forms",
    }
    return render(request, "console/field_list.html", ctx)


@admin_required
def field_create(request):
    return _field_form(request, None)


@admin_required
def field_edit(request, pk):
    from apps.customfields.models import CustomField

    return _field_form(request, get_object_or_404(_own(request, CustomField), pk=pk))


def _field_form(request, field):
    from .forms import customfield_form_class

    CustomFieldForm = customfield_form_class()
    if request.method == "POST":
        form = CustomFieldForm(request.POST, instance=field, organization=request.organization)
        if form.is_valid():
            form.save()
            messages.success(request, "Custom field saved.")
            return redirect("console:field_list")
    else:
        form = CustomFieldForm(instance=field, organization=request.organization)
    return render(
        request, "console/field_form.html", {"form": form, "field": field, "section": "forms"}
    )


@admin_required
def field_delete(request, pk):
    from apps.customfields.models import CustomField, TicketFieldValue

    if request.method == "POST":
        field = get_object_or_404(_own(request, CustomField), pk=pk)
        if TicketFieldValue.objects.filter(field=field).exists():
            # Deleting the field would take every ticket's answer with it.
            field.is_active = False
            field.save(update_fields=["is_active"])
            messages.success(request, "Custom field retired: tickets keep their answers.")
        else:
            field.delete()
            messages.success(request, "Custom field deleted.")
    return redirect("console:field_list")


@admin_required
def reqform_create(request):
    return _reqform_form(request, None)


@admin_required
def reqform_edit(request, pk):
    from apps.customfields.models import RequestForm

    return _reqform_form(request, get_object_or_404(_own(request, RequestForm), pk=pk))


def _reqform_form(request, reqform):
    from apps.customfields.models import CustomField, RequestFormField

    from .forms import requestform_form_class

    RequestFormForm = requestform_form_class()
    if request.method == "POST":
        form = RequestFormForm(request.POST, instance=reqform, organization=request.organization)
        if form.is_valid():
            obj = form.save()
            # Rebuild the form's field set from checked custom fields.
            RequestFormField.objects.filter(form=obj).delete()
            own = {str(pk) for pk in _own(request, CustomField).values_list("pk", flat=True)}
            chosen = [pk for pk in request.POST.getlist("form_fields") if pk in own]
            for i, field_id in enumerate(chosen):
                RequestFormField.objects.create(form=obj, field_id=field_id, order=i)
            messages.success(request, f"Request form “{obj.name}” saved.")
            return redirect("console:field_list")
    else:
        form = RequestFormForm(instance=reqform, organization=request.organization)
    selected_ids = list(reqform.fields.values_list("id", flat=True)) if reqform else []
    return render(
        request,
        "console/reqform_form.html",
        {
            "form": form,
            "reqform": reqform,
            "all_fields": _own(request, CustomField).filter(is_active=True),
            "selected_ids": selected_ids,
            "section": "forms",
        },
    )


@admin_required
def reqform_delete(request, pk):
    from apps.customfields.models import RequestForm

    if request.method == "POST":
        get_object_or_404(_own(request, RequestForm), pk=pk).delete()
        messages.success(request, "Request form deleted.")
    return redirect("console:field_list")
