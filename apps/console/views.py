from zoneinfo import available_timezones

from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.inbox.models import Inbox

from .decorators import admin_required
from .forms import InboxForm


@admin_required
def settings_home(request):
    ctx = {
        "inbox_count": Inbox.objects.count(),
        "active_inbox_count": Inbox.objects.filter(active=True).count(),
        "default_inbox": Inbox.get_default(),
        "section": "home",
    }
    return render(request, "console/settings_home.html", ctx)


@admin_required
def inbox_list(request):
    ctx = {"inboxes": Inbox.objects.all(), "section": "email"}
    return render(request, "console/inbox_list.html", ctx)


@admin_required
def inbox_create(request):
    return _inbox_form(request, None)


@admin_required
def inbox_edit(request, pk):
    return _inbox_form(request, get_object_or_404(Inbox, pk=pk))


def _inbox_form(request, inbox):
    if request.method == "POST":
        form = InboxForm(request.POST, instance=inbox)
        if form.is_valid():
            obj = form.save()
            _enforce_single_default(obj)
            messages.success(request, f"Inbox “{obj.name}” saved.")
            return redirect("console:inbox_list")
    else:
        form = InboxForm(instance=inbox)
    ctx = {"form": form, "inbox": inbox, "section": "email"}
    return render(request, "console/inbox_form.html", ctx)


@admin_required
def inbox_delete(request, pk):
    inbox = get_object_or_404(Inbox, pk=pk)
    if request.method == "POST":
        name = inbox.name
        inbox.delete()
        messages.success(request, f"Inbox “{name}” deleted.")
        return redirect("console:inbox_list")
    return render(
        request, "console/inbox_confirm_delete.html", {"inbox": inbox, "section": "email"}
    )


def _enforce_single_default(inbox):
    """Only one inbox may be the default."""
    if inbox.is_default:
        Inbox.objects.exclude(pk=inbox.pk).filter(is_default=True).update(is_default=False)


@admin_required
def sla_policy_list(request):
    from apps.sla.models import SLAPolicy

    ctx = {
        "policies": SLAPolicy.objects.select_related("organization", "department"),
        "section": "sla",
    }
    return render(request, "console/sla_policy_list.html", ctx)


@admin_required
def sla_policy_create(request):
    return _sla_policy_form(request, None)


@admin_required
def sla_policy_edit(request, pk):
    from apps.sla.models import SLAPolicy

    return _sla_policy_form(request, get_object_or_404(SLAPolicy, pk=pk))


@admin_required
@require_POST
def sla_policy_delete(request, pk):
    from apps.sla.models import SLAPolicy

    policy = get_object_or_404(SLAPolicy, pk=pk)
    if policy.is_default:
        messages.error(request, "The default policy cannot be deleted.")
    else:
        policy.delete()
        messages.success(request, f"Policy “{policy.name}” deleted.")
    return redirect("console:sla_policy_list")


def _sla_policy_form(request, policy):
    from apps.sla.models import SLAPolicy

    from .forms import sla_policy_form_class

    form_class = sla_policy_form_class()
    if request.method == "POST":
        form = form_class(request.POST, instance=policy)
        if form.is_valid():
            # Read first: saving a new default takes the old one's place.
            default = SLAPolicy.default()
            with transaction.atomic():
                obj = form.save()
                if policy is None:
                    obj.copy_targets_from(default)
            messages.success(request, f"Policy “{obj.name}” saved.")
            return redirect("console:sla_policy_list")
    else:
        form = form_class(instance=policy)
    ctx = {"form": form, "policy": policy, "section": "sla"}
    return render(request, "console/sla_policy_form.html", ctx)


@admin_required
def sla_settings(request, pk=None):
    from apps.sla.models import WEEKDAYS, BusinessSchedule, SlaCheckStatus, SLAPolicy

    policy = get_object_or_404(SLAPolicy, pk=pk) if pk else SLAPolicy.default()
    targets = list(policy.targets.all())
    schedule = BusinessSchedule.active()
    if schedule is None:
        schedule = BusinessSchedule.objects.create(name="Default schedule")

    if request.method == "POST":
        for target in targets:
            resp = request.POST.get(f"response_{target.priority}")
            reso = request.POST.get(f"resolution_{target.priority}")
            if resp and resp.isdigit():
                target.response_minutes = int(resp)
            if reso and reso.isdigit():
                target.resolution_minutes = int(reso)
            target.active = request.POST.get(f"active_{target.priority}") == "on"
            target.save()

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

        messages.success(request, "SLA policies updated.")
        if pk:
            return redirect("console:sla_policy_targets", pk=policy.pk)
        return redirect("console:sla_settings")

    ctx = {
        "policy": policy,
        "targets": targets,
        "schedule": schedule,
        "sla_check_status": SlaCheckStatus.get_solo(),
        "weekdays": WEEKDAYS,
        "schedule_days": schedule.workday_set(),
        "timezones": sorted(available_timezones()),
        "section": "sla",
    }
    return render(request, "console/sla_settings.html", ctx)


# ── Automation: rules + macros ──────────────────────────────────────────────


@admin_required
def automation_home(request):
    from apps.automation.models import AssignmentGroup, AutomationRule, Macro

    ctx = {
        "rules": AutomationRule.objects.all(),
        "groups": AssignmentGroup.objects.all(),
        "macros": Macro.objects.all(),
        "section": "automation",
    }
    return render(request, "console/automation_home.html", ctx)


@admin_required
def group_create(request):
    return _group_form(request, None)


@admin_required
def group_edit(request, pk):
    from apps.automation.models import AssignmentGroup

    return _group_form(request, get_object_or_404(AssignmentGroup, pk=pk))


def _group_form(request, group):
    from .forms import assignment_group_form_class

    GroupForm = assignment_group_form_class()
    if request.method == "POST":
        form = GroupForm(request.POST, instance=group)
        if form.is_valid():
            obj = form.save()
            messages.success(request, f"Assignment group “{obj.name}” saved.")
            return redirect("console:automation_home")
    else:
        form = GroupForm(instance=group)
    ctx = {"form": form, "group": group, "section": "automation"}
    return render(request, "console/group_form.html", ctx)


@admin_required
def macro_create(request):
    return _macro_form(request, None)


@admin_required
def macro_edit(request, pk):
    from apps.automation.models import Macro

    return _macro_form(request, get_object_or_404(Macro, pk=pk))


def _macro_form(request, macro):
    from .forms import macro_form_class

    MacroForm = macro_form_class()
    if request.method == "POST":
        form = MacroForm(request.POST, instance=macro)
        if form.is_valid():
            obj = form.save(commit=False)
            if obj.created_by_id is None:
                obj.created_by = request.user
            obj.save()
            messages.success(request, f"Macro “{obj.name}” saved.")
            return redirect("console:automation_home")
    else:
        form = MacroForm(instance=macro)
    return render(
        request, "console/macro_form.html", {"form": form, "macro": macro, "section": "automation"}
    )


@admin_required
def macro_delete(request, pk):
    from apps.automation.models import Macro

    macro = get_object_or_404(Macro, pk=pk)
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

    return _rule_form(request, get_object_or_404(AutomationRule, pk=pk))


def _parse_rule_post(request):
    conditions = []
    fields = request.POST.getlist("cond_field")
    ops = request.POST.getlist("cond_op")
    values = request.POST.getlist("cond_value")
    for f, o, v in zip(fields, ops, values, strict=False):
        if f and v:
            conditions.append({"field": f, "op": o or "eq", "value": v})
    actions = []
    atypes = request.POST.getlist("act_type")
    avalues = request.POST.getlist("act_value")
    for t, v in zip(atypes, avalues, strict=False):
        if t and v != "":
            actions.append({"type": t, "value": v})
    return conditions, actions


def _rule_form(request, rule):
    from apps.automation.engine import ACTION_TYPES, CONDITION_FIELDS
    from apps.automation.models import AssignmentGroup, AutomationRule

    if request.method == "POST":
        conditions, actions = _parse_rule_post(request)
        name = request.POST.get("name", "").strip()
        trigger = request.POST.get("trigger", "on_create")
        is_active = request.POST.get("is_active") == "on"
        order = request.POST.get("order", "0")
        if name:
            if rule is None:
                rule = AutomationRule()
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
            rule.save()
            messages.success(request, f"Rule “{rule.name}” saved.")
            return redirect("console:automation_home")
        messages.error(request, "Rule name is required.")
    ctx = {
        "rule": rule,
        "condition_fields": CONDITION_FIELDS,
        "action_types": ACTION_TYPES,
        "triggers": AutomationRule.TRIGGER_CHOICES,
        "groups": AssignmentGroup.objects.all(),
        "section": "automation",
    }
    return render(request, "console/rule_form.html", ctx)


@admin_required
def rule_delete(request, pk):
    from apps.automation.models import AutomationRule

    rule = get_object_or_404(AutomationRule, pk=pk)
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
        "keys": ApiKey.objects.select_related("user"),
        "webhooks": Webhook.objects.defer("secret"),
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
        key = ApiKey.objects.create(name=name, user=request.user)
        request.session["new_api_key"] = key.raw_key
        messages.success(request, "API key created — copy it now, it won't be shown in full again.")
    return redirect("console:api_home")


@admin_required
def key_delete(request, pk):
    from apps.api.models import ApiKey

    if request.method == "POST":
        ApiKey.objects.filter(pk=pk).delete()
        messages.success(request, "API key revoked.")
    return redirect("console:api_home")


@admin_required
def webhook_create(request):
    return _webhook_form(request, None)


@admin_required
def webhook_edit(request, pk):
    from apps.api.models import Webhook

    webhook = get_object_or_404(Webhook.objects.defer("secret"), pk=pk)
    return _webhook_form(request, webhook)


def _webhook_form(request, webhook):
    from .forms import webhook_form_class

    WebhookForm = webhook_form_class()
    if request.method == "POST":
        form = WebhookForm(request.POST, instance=webhook)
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
        form = WebhookForm(instance=webhook)
    return render(
        request, "console/webhook_form.html", {"form": form, "webhook": webhook, "section": "api"}
    )


@admin_required
def webhook_rotate_secret(request, pk):
    """Replace the signing secret and show the new one once (issue #42)."""
    from apps.api.models import Webhook

    if request.method == "POST":
        webhook = get_object_or_404(Webhook.objects.defer("secret"), pk=pk)
        webhook.secret = ""  # Webhook.save() mints the replacement token_urlsafe(32)
        webhook.save()
        request.session["new_webhook_secret"] = webhook.secret
        messages.success(request, "Signing secret rotated — copy it now, it is shown once.")
    return redirect("console:api_home")


@admin_required
def webhook_delete(request, pk):
    from apps.api.models import Webhook

    if request.method == "POST":
        Webhook.objects.filter(pk=pk).delete()
        messages.success(request, "Webhook deleted.")
    return redirect("console:api_home")


# ── Custom fields + request forms ───────────────────────────────────────────


@admin_required
def field_list(request):
    from apps.customfields.models import CustomField, RequestForm

    ctx = {
        "fields": CustomField.objects.all(),
        "forms_list": RequestForm.objects.all(),
        "section": "forms",
    }
    return render(request, "console/field_list.html", ctx)


@admin_required
def field_create(request):
    return _field_form(request, None)


@admin_required
def field_edit(request, pk):
    from apps.customfields.models import CustomField

    return _field_form(request, get_object_or_404(CustomField, pk=pk))


def _field_form(request, field):
    from .forms import customfield_form_class

    CustomFieldForm = customfield_form_class()
    if request.method == "POST":
        form = CustomFieldForm(request.POST, instance=field)
        if form.is_valid():
            form.save()
            messages.success(request, "Custom field saved.")
            return redirect("console:field_list")
    else:
        form = CustomFieldForm(instance=field)
    return render(
        request, "console/field_form.html", {"form": form, "field": field, "section": "forms"}
    )


@admin_required
def field_delete(request, pk):
    from apps.customfields.models import CustomField, TicketFieldValue

    if request.method == "POST":
        field = get_object_or_404(CustomField, pk=pk)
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

    return _reqform_form(request, get_object_or_404(RequestForm, pk=pk))


def _reqform_form(request, reqform):
    from apps.customfields.models import CustomField, RequestFormField

    from .forms import requestform_form_class

    RequestFormForm = requestform_form_class()
    if request.method == "POST":
        form = RequestFormForm(request.POST, instance=reqform)
        if form.is_valid():
            obj = form.save()
            # Rebuild the form's field set from checked custom fields.
            RequestFormField.objects.filter(form=obj).delete()
            for i, field_id in enumerate(request.POST.getlist("form_fields")):
                if field_id.isdigit():
                    RequestFormField.objects.create(form=obj, field_id=int(field_id), order=i)
            messages.success(request, f"Request form “{obj.name}” saved.")
            return redirect("console:field_list")
    else:
        form = RequestFormForm(instance=reqform)
    selected_ids = list(reqform.fields.values_list("id", flat=True)) if reqform else []
    return render(
        request,
        "console/reqform_form.html",
        {
            "form": form,
            "reqform": reqform,
            "all_fields": CustomField.objects.filter(is_active=True),
            "selected_ids": selected_ids,
            "section": "forms",
        },
    )


@admin_required
def reqform_delete(request, pk):
    from apps.customfields.models import RequestForm

    if request.method == "POST":
        RequestForm.objects.filter(pk=pk).delete()
        messages.success(request, "Request form deleted.")
    return redirect("console:field_list")
