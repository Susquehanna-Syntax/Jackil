import re

from django import forms
from django.db import transaction

from apps.accounts.models import User
from apps.inbox.ingest import get_or_create_requester
from apps.tenancy.access import staff_of
from apps.tenancy.models import Organization, OrganizationMembership
from apps.tenancy.slugs import free_slug

from .models import CompanyProfile, ContactProfile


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
