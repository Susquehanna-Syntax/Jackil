from datetime import datetime
from zoneinfo import available_timezones

from django import forms
from django.db.models import Q

from apps.inbox.models import Inbox
from apps.tenancy.access import approvers_of, staff_of
from apps.tenancy.forms import TenantFormMixin
from apps.ui.forms import PickMany

# Password fields we keep unchanged when the admin leaves them blank on edit.
SECRET_FIELDS = ("smtp_password", "imap_password")


class InboxForm(TenantFormMixin, forms.ModelForm):
    class Meta:
        model = Inbox
        fields = [
            "name",
            "email_address",
            "is_default",
            "active",
            "signature",
            "default_department",
            "default_priority",
            "default_assignee",
            "smtp_host",
            "smtp_port",
            "smtp_username",
            "smtp_password",
            "smtp_use_tls",
            "imap_host",
            "imap_port",
            "imap_username",
            "imap_password",
            "imap_use_ssl",
            "imap_folder",
        ]
        widgets = {
            "smtp_password": forms.PasswordInput(render_value=False),
            "imap_password": forms.PasswordInput(render_value=False),
            "signature": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Attach design-system classes to each widget.
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs.setdefault("class", "form-check")
            elif isinstance(widget, forms.Textarea):
                widget.attrs.setdefault("class", "form-textarea")
            elif isinstance(widget, forms.Select):
                widget.attrs.setdefault("class", "form-select")
            else:
                widget.attrs.setdefault("class", "form-input")
        # On edit, blank password means "keep the stored value".
        if self.instance and self.instance.pk:
            for field in SECRET_FIELDS:
                self.fields[field].required = False
                self.fields[field].widget.attrs["placeholder"] = "•••••• (unchanged)"
        # Optional routing defaults: an omitted priority falls back to the
        # model default rather than rejecting the whole form.
        self.fields["default_priority"].required = False

    def clean(self):
        cleaned = super().clean()
        if self.instance and self.instance.pk:
            for field in SECRET_FIELDS:
                if not cleaned.get(field):
                    cleaned[field] = getattr(self.instance, field)
        if not cleaned.get("default_priority"):
            cleaned["default_priority"] = self.instance.default_priority or "medium"
        return cleaned


def macro_form_class():
    from apps.accounts.models import User
    from apps.automation.macros import ACTION_TYPES, PLACEHOLDERS, wanted
    from apps.automation.models import Macro
    from apps.tenancy.access import staff_of
    from apps.tickets.models import Ticket

    unchanged = [("", "No change")]

    class MacroForm(TenantFormMixin, forms.ModelForm):
        class Meta:
            model = Macro
            fields = ["name", "body", "is_shared"]
            widgets = {"body": forms.Textarea(attrs={"rows": 6})}

        # What it does to the ticket: one field for each kind of action.
        set_status = forms.ChoiceField(
            label="Set the status to", required=False, choices=unchanged + Ticket.PICKABLE_STATUSES
        )
        set_priority = forms.ChoiceField(
            label="Set the priority to",
            required=False,
            choices=unchanged + Ticket.PRIORITY_CHOICES,
        )
        assign = forms.ModelChoiceField(
            User.objects.none(), label="Assign to", required=False, empty_label="No change"
        )
        add_tag = forms.CharField(
            label="Add tags", required=False, max_length=200, help_text="With commas between them."
        )

        def __init__(self, *args, organization, **kwargs):
            super().__init__(*args, organization=organization, **kwargs)
            people = staff_of(organization).filter(is_active=True).order_by("username")
            self.fields["assign"].queryset = people
            self.fields["assign"].label_from_instance = lambda p: p.get_full_name() or p.username
            self.initial = {**wanted(self.instance), **self.initial}
            self.fields["body"].help_text = "Placeholders: " + ", ".join(
                "{{" + name + "}}" for name in PLACEHOLDERS
            )
            for field in self.fields.values():
                w = field.widget
                if isinstance(w, forms.CheckboxInput):
                    w.attrs.setdefault("class", "form-check")
                elif isinstance(w, forms.Textarea):
                    w.attrs.setdefault("class", "form-textarea")
                elif isinstance(w, forms.Select):
                    w.attrs.setdefault("class", "form-select")
                else:
                    w.attrs.setdefault("class", "form-input")

        def clean(self):
            data = super().clean()
            values = {name: data.get(name) for name in ACTION_TYPES}
            if values["assign"]:
                values["assign"] = values["assign"].pk
            self.instance.actions = [
                {"type": name, "value": value} for name, value in values.items() if value
            ]
            return data

    return MacroForm


def assignment_group_form_class():
    from apps.accounts.models import User
    from apps.automation.models import AssignmentGroup

    class AssignmentGroupForm(TenantFormMixin, forms.ModelForm):
        class Meta:
            model = AssignmentGroup
            fields = ["name", "strategy", "members"]
            widgets = {"members": PickMany(none="Choose people")}

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # Only users an assignment could land on are worth picking, but
            # current members stay offered so editing cannot silently drop
            # one that has gone inactive or changed role.
            staff = staff_of(self.instance.organization).filter(is_active=True)
            eligible = Q(pk__in=staff.values("pk"))
            if self.instance.pk:
                eligible |= Q(pk__in=self.instance.members.values("pk"))
            self.fields["members"].queryset = User.objects.filter(eligible).order_by("username")
            for field in self.fields.values():
                w = field.widget
                if isinstance(w, forms.CheckboxInput):
                    w.attrs.setdefault("class", "form-check")
                elif isinstance(w, forms.Select):
                    w.attrs.setdefault("class", "form-select")
                else:
                    w.attrs.setdefault("class", "form-input")

    return AssignmentGroupForm


def webhook_form_class():
    from apps.api.models import Webhook

    class WebhookForm(TenantFormMixin, forms.ModelForm):
        events = forms.MultipleChoiceField(
            choices=Webhook.EVENT_CHOICES, widget=forms.CheckboxSelectMultiple
        )

        class Meta:
            model = Webhook
            fields = ["name", "url", "events", "is_active"]

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            for field in self.fields.values():
                w = field.widget
                if isinstance(w, forms.CheckboxInput | forms.CheckboxSelectMultiple):
                    w.attrs.setdefault("class", "form-check")
                elif isinstance(w, forms.Select):
                    w.attrs.setdefault("class", "form-select")
                else:
                    w.attrs.setdefault("class", "form-input")

        def clean_events(self):
            chosen = self.cleaned_data["events"]
            return ["*"] if "*" in chosen else chosen

    return WebhookForm


def customfield_form_class():
    from apps.customfields.models import CustomField

    class CustomFieldForm(TenantFormMixin, forms.ModelForm):
        class Meta:
            model = CustomField
            fields = [
                "label",
                "field_type",
                "choices",
                "help_text",
                "required",
                "is_active",
                "order",
            ]
            widgets = {"choices": forms.Textarea(attrs={"rows": 4})}

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            for field in self.fields.values():
                w = field.widget
                if isinstance(w, forms.CheckboxInput):
                    w.attrs.setdefault("class", "form-check")
                elif isinstance(w, forms.Textarea):
                    w.attrs.setdefault("class", "form-textarea")
                elif isinstance(w, forms.Select):
                    w.attrs.setdefault("class", "form-select")
                else:
                    w.attrs.setdefault("class", "form-input")

    return CustomFieldForm


def approver_label(person):
    name = person.get_full_name() or person.username
    return f"{name} (customer)" if person.role == "customer" else name


def requestform_form_class():
    from apps.customfields.models import RequestForm

    class RequestFormForm(TenantFormMixin, forms.ModelForm):
        class Meta:
            model = RequestForm
            fields = [
                "name",
                "description",
                "intro",
                "ticket_type",
                "department",
                "approval_required",
                "approvers",
                "approval_mode",
                "is_active",
                "order",
            ]
            labels = {
                "approval_required": "Tickets from this form have to be approved first",
                "approval_mode": "How many have to approve",
            }
            widgets = {
                "intro": forms.Textarea(attrs={"rows": 3}),
                "approvers": PickMany(none="Choose people"),
            }

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # Left out, it keeps the value it has.
            self.fields["ticket_type"].required = False
            self.fields["approval_mode"].required = False
            people = approvers_of(self.instance.organization)
            self.fields["approvers"].queryset = people.order_by("username")
            self.fields["approvers"].label_from_instance = approver_label
            for field in self.fields.values():
                w = field.widget
                if isinstance(w, forms.CheckboxInput | forms.CheckboxSelectMultiple):
                    w.attrs.setdefault("class", "form-check")
                elif isinstance(w, forms.Textarea):
                    w.attrs.setdefault("class", "form-textarea")
                elif isinstance(w, forms.Select):
                    w.attrs.setdefault("class", "form-select")
                else:
                    w.attrs.setdefault("class", "form-input")

        def clean_ticket_type(self):
            return self.cleaned_data.get("ticket_type") or self.instance.ticket_type or "request"

        def clean_approval_mode(self):
            return self.cleaned_data.get("approval_mode") or self.instance.approval_mode

        def clean(self):
            data = super().clean()
            if data.get("approval_required") and not data.get("approvers"):
                self.add_error("approvers", "Choose who can approve them.")
            return data

    return RequestFormForm


def sla_policy_form_class():
    from apps.sla.models import SLAPolicy

    class SLAPolicyForm(TenantFormMixin, forms.ModelForm):
        class Meta:
            model = SLAPolicy
            fields = [
                "name",
                "department",
                "schedule",
                "warn_at_percent",
                "monthly_hours_allowance",
                "is_default",
                "active",
            ]

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            for field in self.fields.values():
                w = field.widget
                if isinstance(w, forms.CheckboxInput):
                    w.attrs.setdefault("class", "form-check")
                elif isinstance(w, forms.Select):
                    w.attrs.setdefault("class", "form-select")
                else:
                    w.attrs.setdefault("class", "form-input")

        def _get_validation_exclusions(self):
            # SLAPolicy.save() takes the fallback from the previous policy, so
            # the one-default index would reject every save made through here.
            exclusions = super()._get_validation_exclusions()
            exclusions.add("is_default")
            return exclusions

    return SLAPolicyForm


def parse_holiday_lines(value):
    """Parse the schedule editor's one ``date,name`` line per holiday."""
    holidays = []
    seen = set()
    for number, line in enumerate(value.splitlines(), start=1):
        if not line.strip():
            continue
        day, separator, name = line.partition(",")
        if not separator or not name.strip():
            raise ValueError(f"Line {number}: use date,name (for example 2025-01-01,New Year).")
        try:
            parsed = datetime.strptime(day.strip(), "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError(f"Line {number}: use a date in YYYY-MM-DD format.") from exc
        if len(name.strip()) > 100:
            raise ValueError(f"Line {number}: use a name of 100 characters or less.")
        if parsed in seen:
            raise ValueError(f"Line {number}: duplicate holiday date {parsed.isoformat()}.")
        seen.add(parsed)
        holidays.append((parsed, name.strip()))
    return holidays


def sla_schedule_form_class():
    from apps.sla.models import WEEKDAYS, BusinessSchedule, Holiday

    class BusinessScheduleForm(TenantFormMixin, forms.ModelForm):
        holidays = forms.CharField(
            required=False,
            label="Holidays (date,name per line)",
            help_text="Use YYYY-MM-DD, for example 2025-01-01,New Year.",
            widget=forms.Textarea(attrs={"rows": 6, "placeholder": "2025-01-01,New Year"}),
        )

        workdays = forms.MultipleChoiceField(choices=WEEKDAYS, label="Working days")

        class Meta:
            model = BusinessSchedule
            labels = {"is_active": "Used by every policy without a schedule of its own"}
            fields = [
                "name",
                "mode",
                "workday_start",
                "workday_end",
                "workdays",
                "timezone",
                "is_active",
            ]
            widgets = {
                # %H:%M: a time field in the browser shows nothing for "09:00:00".
                "workday_start": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
                "workday_end": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            }

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.initial["workdays"] = [str(day) for day in sorted(self.instance.workday_set())]
            if self.instance.pk:
                self.fields["holidays"].initial = "\n".join(
                    f"{holiday.date.isoformat()},{holiday.name}"
                    for holiday in self.instance.holidays.all()
                )
            self.fields["timezone"].widget = forms.Select(
                choices=[(zone, zone) for zone in sorted(available_timezones())]
            )
            for field in self.fields.values():
                widget = field.widget
                if isinstance(widget, forms.CheckboxInput):
                    widget.attrs.setdefault("class", "form-check")
                elif isinstance(widget, forms.Textarea):
                    widget.attrs.setdefault("class", "form-textarea")
                elif isinstance(widget, forms.Select):
                    widget.attrs.setdefault("class", "form-select")
                else:
                    widget.attrs.setdefault("class", "form-input")

        def clean_timezone(self):
            zone = self.cleaned_data["timezone"]
            if zone not in available_timezones():
                raise forms.ValidationError("Choose a valid IANA time zone.")
            return zone

        def clean_workdays(self):
            return ",".join(sorted(self.cleaned_data["workdays"]))

        def clean(self):
            data = super().clean()
            opens, closes = data.get("workday_start"), data.get("workday_end")
            if data.get("mode") == "business" and opens and closes and closes <= opens:
                self.add_error("workday_end", "The day must end after it starts.")
            return data

        def clean_holidays(self):
            try:
                return parse_holiday_lines(self.cleaned_data.get("holidays", ""))
            except ValueError as exc:
                raise forms.ValidationError(str(exc)) from exc

        def save(self, commit=True):
            schedule = super().save(commit=commit)
            if commit and schedule.is_active:
                # Only one can be the active one; the last to be chosen is.
                BusinessSchedule.objects.for_org(schedule.organization).exclude(
                    pk=schedule.pk
                ).update(is_active=False)
            if commit:
                Holiday.objects.filter(schedule=schedule).delete()
                Holiday.objects.bulk_create(
                    Holiday(schedule=schedule, date=day, name=name)
                    for day, name in self.cleaned_data["holidays"]
                )
            return schedule

    return BusinessScheduleForm
