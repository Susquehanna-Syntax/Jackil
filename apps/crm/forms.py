import re

from django import forms
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.inbox.ingest import get_or_create_requester
from apps.tenancy.access import staff_of
from apps.tenancy.models import Organization, OrganizationMembership
from apps.tenancy.slugs import free_slug

from . import deals
from .models import Activity, CompanyProfile, ContactProfile, Deal, Stage


def _style(fields):
    for field in fields.values():
        if isinstance(field.widget, forms.CheckboxInput):
            continue
        select = isinstance(field.widget, forms.Select)
        field.widget.attrs["class"] = "form-select" if select else "form-input"


def ticket_prefix(name):
    """A free prefix for a company's ticket keys: ACME, then ACME2, ..."""
    base = re.sub(r"[^A-Z0-9]", "", name.upper()).lstrip("0123456789")[:5]
    base = base if len(base) > 1 else "CO"
    taken = set(Organization.objects.values_list("ticket_key_prefix", flat=True))
    prefix, n = base, 1
    while prefix in taken:
        n += 1
        prefix = f"{base}{n}"
    return prefix


class CompanyForm(forms.ModelForm):
    name = forms.CharField(max_length=120)

    class Meta:
        model = CompanyProfile
        fields = [
            "status",
            "account_owner",
            "industry",
            "website",
            "phone",
            "billing_email",
            "address",
            "city",
            "region",
            "postal_code",
            "country",
            "tax_id",
            "payment_terms_days",
            "hourly_rate",
            "notes",
        ]
        widgets = {"notes": forms.Textarea(attrs={"rows": 4})}

    field_order = ["name"]

    def __init__(self, *args, user, can_rename, staff_in, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.fields["website"].assume_scheme = "https"
        self.fields["account_owner"].queryset = staff_of(staff_in).order_by("username")
        if self.instance.organization_id:
            self.fields["name"].initial = self.instance.organization.name
        if not can_rename:
            del self.fields["name"]
        _style(self.fields)

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        same = Organization.objects.filter(name__iexact=name)
        if same.exclude(pk=self.instance.organization_id).exists():
            raise forms.ValidationError("There is a company with this name already.")
        return name

    @transaction.atomic
    def save(self, commit=True):
        profile = self.instance
        if not profile.organization_id:
            organization = Organization(name=self.cleaned_data["name"])
            organization.slug = free_slug(organization, organization.name, "company")
            organization.ticket_key_prefix = ticket_prefix(organization.name)
            organization.full_clean()
            organization.save()
            profile.organization = organization
        elif "name" in self.cleaned_data:
            profile.organization.name = self.cleaned_data["name"]
            profile.organization.save(update_fields=["name"])
        if profile._state.adding:
            profile.created_by = self.user
        profile.save()
        if self.user.organization_id != profile.organization_id:
            self._join(self.user)
        owner = profile.account_owner
        if owner and owner.organization_id != profile.organization_id:
            self._join(owner)
        return profile

    def _join(self, person):
        """Nobody can work on a company they are not in."""
        OrganizationMembership.objects.get_or_create(
            user=person, organization=self.instance.organization
        )


class ContactForm(forms.ModelForm):
    first_name = forms.CharField(max_length=150)
    last_name = forms.CharField(max_length=150, required=False)
    email = forms.EmailField()
    phone = forms.CharField(max_length=20, required=False)

    class Meta:
        model = ContactProfile
        fields = [
            "job_title",
            "mobile",
            "primary",
            "billing_contact",
            "marketing_opt_in",
            "notes",
        ]
        widgets = {"notes": forms.Textarea(attrs={"rows": 4})}

    ON_USER = ("first_name", "last_name", "email", "phone")
    field_order = [*ON_USER, "job_title", "mobile"]

    def __init__(self, *args, user, may_readdress, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        person = self.instance.user
        for name in self.ON_USER:
            self.fields[name].initial = getattr(person, name)
        # Single sign-on and password resets find an account by its address, so
        # whoever changes it can give the account away: an admin of accounts may,
        # until its owner has signed in; nobody else, ever.
        claimed = person.has_usable_password() or person.last_login
        if person.pk and (claimed or not may_readdress):
            self.fields["email"].disabled = True
            self.fields["email"].help_text = (
                "They sign in with this address." if claimed else "An admin can change this."
            )
        _style(self.fields)

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        same = User.objects.filter(email__iexact=email)
        if same.exclude(pk=self.instance.user.pk).exists():
            raise forms.ValidationError("This address belongs to another account already.")
        return email

    @transaction.atomic
    def save(self, commit=True):
        profile, data = self.instance, self.cleaned_data
        if profile._state.adding:
            profile.created_by = self.user
        if profile.user.pk is None:
            profile.user = get_or_create_requester(
                data["email"], organization=profile.user.organization
            )
        for name in self.ON_USER:
            setattr(profile.user, name, data[name])
        profile.user.save(update_fields=[*self.ON_USER, "updated_at"])
        profile.save()
        return profile


def people_at(organization):
    people = User.objects.filter(organization=organization, role="customer", is_active=True)
    return people.order_by("first_name", "username")


class ActivityForm(forms.ModelForm):
    """Something that happened, or a follow-up when the instance is one."""

    class Meta:
        model = Activity
        fields = ["kind", "subject", "contact", "deal", "done_at", "due_at", "owner", "body"]
        widgets = {
            "body": forms.Textarea(attrs={"rows": 6}),
            **dict.fromkeys(
                ("done_at", "due_at"),
                forms.DateTimeInput(attrs={"type": "datetime-local"}, format="%Y-%m-%dT%H:%M"),
            ),
        }

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        activity = self.instance
        for name in ("kind", "done_at") if activity.is_task else ("due_at", "owner"):
            del self.fields[name]
        organization = activity.organization
        self.fields["contact"].queryset = people_at(organization)
        self.fields["deal"].queryset = Deal.objects.for_org(organization)
        if activity.is_task:
            self.fields["due_at"].required = True
            staff = staff_of(organization).filter(is_active=True)
            self.fields["owner"].queryset = staff.order_by("username")
        else:
            self.fields["kind"].choices = Activity.LOG_KINDS
            self.fields["done_at"].required = True
        _style(self.fields)

    def clean_done_at(self):
        when = self.cleaned_data["done_at"]
        if when and when > timezone.now():
            raise forms.ValidationError("That is still to come. Add a follow-up instead.")
        return when

    def save(self, commit=True):
        activity = self.instance
        if activity._state.adding:
            activity.created_by = self.user
        if {"due_at", "owner"} & set(self.changed_data):
            activity.reminded_at = None
        activity.save()
        return activity


class DealForm(forms.ModelForm):
    """*companies* are the ones to choose from, for a deal that has none yet."""

    class Meta:
        model = Deal
        fields = [
            "title",
            "organization",
            "stage",
            "contact",
            "owner",
            "amount_one_time",
            "amount_monthly",
            "expected_close",
            "source",
            "notes",
        ]
        widgets = {
            "notes": forms.Textarea(attrs={"rows": 4}),
            "expected_close": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        }

    def __init__(self, *args, user, companies, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        if self.instance.organization_id:
            organization = self.instance.organization
            del self.fields["organization"]
            self.fields["contact"].queryset = people_at(organization)
            self.fields["owner"].queryset = staff_of(organization).order_by("username")
        else:
            # Who can be chosen depends on the company, so that comes after.
            del self.fields["contact"], self.fields["owner"]
            self.fields["organization"].queryset = companies.order_by("name")
        if self.instance.pk:
            del self.fields["stage"]
        else:
            stages = Stage.objects.filter(kind=Stage.OPEN).select_related("pipeline")
            field = self.fields["stage"]
            field.queryset = stages.order_by("-pipeline__is_default", "pipeline__name", "order")
            if len({stage.pipeline_id for stage in field.queryset}) > 1:
                field.label_from_instance = lambda stage: f"{stage.pipeline}: {stage}"
            field.initial = field.queryset.first()
            field.empty_label = None
        _style(self.fields)

    def save(self, commit=True):
        if self.instance.pk:
            self.instance.save(update_fields=[*self.fields, "updated_at"])
        else:
            deals.start(self.instance, self.user)
        return self.instance


class MoveForm(forms.Form):
    stage = forms.ModelChoiceField(Stage.objects.none(), empty_label=None)
    lost_reason = forms.CharField(
        label="Why was it lost?",
        max_length=300,
        required=False,
        help_text="Only for a lost deal.",
    )

    def __init__(self, *args, deal, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.deal, self.user = deal, user
        self.fields["stage"].queryset = Stage.objects.filter(pipeline=deal.stage.pipeline_id)
        _style(self.fields)

    def clean(self):
        data = super().clean()
        if data.get("stage") and not self.errors:
            # Everything is checked there, so there is nothing left for a save().
            deals.move(self.deal, data["stage"], self.user, data["lost_reason"])
        return data
