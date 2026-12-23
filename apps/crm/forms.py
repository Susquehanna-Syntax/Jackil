import io
import re
from datetime import timedelta
from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models.functions import Lower
from django.utils import timezone
from PIL import Image, UnidentifiedImageError

from apps.accounts.models import User
from apps.inbox.ingest import get_or_create_requester
from apps.reports.schedule import is_email, split_recipients
from apps.sla.models import SLAPolicy
from apps.tenancy.models import Organization, OrganizationMembership
from apps.tenancy.slugs import free_slug

from . import deals, stripe
from .access import team_of
from .accounting.client import percent_key
from .models import (
    Activity,
    CatalogItem,
    ClientReport,
    CompanyProfile,
    ContactProfile,
    Contract,
    ContractLine,
    CrmSettings,
    Deal,
    Invoice,
    InvoiceLine,
    Payment,
    Quote,
    QuoteLine,
    Stage,
    TaxRate,
)


def _full_name(person):
    return person.get_full_name() or person.username


def _style(fields):
    for field in fields.values():
        if isinstance(field, forms.ModelChoiceField) and field.queryset.model is User:
            field.label_from_instance = _full_name
        if isinstance(field.widget, forms.CheckboxInput | forms.CheckboxSelectMultiple):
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
        self.fields["account_owner"].queryset = team_of(staff_in).order_by("username")
        if self.instance.organization_id:
            self.fields["name"].initial = self.instance.organization.name
        else:
            self.initial["payment_terms_days"] = CrmSettings.get_solo().payment_terms_days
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
            staff = team_of(organization).filter(is_active=True)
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
            self.fields["owner"].queryset = team_of(organization).order_by("username")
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


class QuoteForm(forms.ModelForm):
    class Meta:
        model = Quote
        fields = ["title", "valid_until", "contact", "deal", "intro", "terms", "starts_project"]
        widgets = {
            "valid_until": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "intro": forms.Textarea(attrs={"rows": 3}),
            "terms": forms.Textarea(attrs={"rows": 6}),
        }

    def __init__(self, *args, may_start_projects, **kwargs):
        super().__init__(*args, **kwargs)
        # Whoever may not make a project cannot have one made by a quote either.
        if not may_start_projects:
            del self.fields["starts_project"]
        self.fields["contact"].queryset = people_at(self.instance.organization)
        self.fields["deal"].queryset = Deal.objects.for_org(self.instance.organization)
        if self.instance.pk is None:
            own = CrmSettings.get_solo()
            self.initial["terms"] = own.default_terms
            self.initial["valid_until"] = timezone.localdate() + timedelta(
                days=own.quote_valid_days
            )
        _style(self.fields)


class LineForm(forms.ModelForm):
    class Meta:
        model = QuoteLine
        fields = [
            "catalog_item",
            "description",
            "quantity",
            "unit_price",
            "discount",
            "tax_rate",
            "recurring",
        ]
        labels = {"discount": "Discount %", "tax_rate": "Tax %", "unit_price": "Price"}
        widgets = {
            "catalog_item": forms.HiddenInput,
            "description": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A percentage reads better without the zeros it is stored with.
        _shorten(self.initial, "discount", "tax_rate", "quantity")
        _style({name: self.fields[name] for name in self.fields if name != "catalog_item"})


def _shorten(initial, *names):
    for name in names:
        if initial.get(name) is not None:
            initial[name] = f"{Decimal(initial[name]).normalize():f}"


class ContractLineForm(LineForm):
    class Meta(LineForm.Meta):
        model = ContractLine
        fields = ["description", "quantity", "unit_price", "discount", "tax_rate"]


class BaseLines(forms.BaseFormSet):
    def lines(self):
        """The rows that were filled in, in the order they are on the page."""
        return [
            form.instance
            for form in self.forms
            if form.cleaned_data and not form.cleaned_data.get("DELETE")
        ]

    def clean(self):
        if any(self.errors):
            return
        most = 10 ** (Quote.TOTAL["max_digits"] - Quote.TOTAL["decimal_places"] - 1)
        if sum(line.net + line.tax for line in self.lines()) >= most:
            raise forms.ValidationError("That is more than one document can hold.")


MAX_LINES = 200


def _lines_of(form):
    return forms.formset_factory(
        form,
        formset=BaseLines,
        extra=0,
        can_delete=True,
        max_num=MAX_LINES,
        validate_max=True,
        absolute_max=MAX_LINES,
    )


class InvoiceLineForm(LineForm):
    #: Which line of the draft this is, so that it stays tied to its time.
    kept = forms.IntegerField(widget=forms.HiddenInput, required=False)

    class Meta(LineForm.Meta):
        model = InvoiceLine
        fields = ["description", "quantity", "unit_price", "discount", "tax_rate"]

    def clean(self):
        data = super().clean()
        self.instance.kept = data.get("kept")
        return data


QuoteLines = _lines_of(LineForm)
InvoiceLines = _lines_of(InvoiceLineForm)
ContractLines = _lines_of(ContractLineForm)


class InvoiceForm(forms.ModelForm):
    class Meta:
        model = Invoice
        fields = ["contact", "terms_days", "notes"]
        widgets = {"notes": forms.Textarea(attrs={"rows": 4})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["contact"].queryset = people_at(self.instance.organization)
        _style(self.fields)


class PaymentForm(forms.ModelForm):
    class Meta:
        model = Payment
        fields = ["amount", "date", "method", "reference"]
        widgets = {"date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")}

    def __init__(self, *args, invoice, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial["amount"] = abs(invoice.balance)
        methods = [row for row in Payment.METHOD_CHOICES if row[0] != Payment.CREDIT]
        self.fields["method"].choices = methods
        _style(self.fields)


class StripeForm(forms.Form):
    """What is there already is never sent back to the browser. A field that is
    left empty keeps it."""

    secret_key = forms.CharField(
        label="Secret or restricted key",
        max_length=255,
        required=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "off"}),
        help_text="Starts with sk_ or rk_. A restricted key needs Checkout Sessions: write "
        "and Balance: read.",
    )
    webhook_secret = forms.CharField(
        label="Signing secret of the webhook",
        max_length=255,
        required=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "off"}),
        help_text="Starts with whsec_.",
    )

    def __init__(self, *args, own, **kwargs):
        super().__init__(*args, **kwargs)
        self.own = own
        _style(self.fields)

    def _kept(self, name, starts):
        typed, there = self.cleaned_data[name], getattr(self.own, f"stripe_{name}")
        if typed and not (typed.startswith(starts) and typed.isascii() and typed.isprintable()):
            raise forms.ValidationError(f"This should start with {' or '.join(starts)}.")
        if not typed and not there:
            raise forms.ValidationError("This is needed.")
        return typed or there

    def clean_secret_key(self):
        key = self._kept("secret_key", ("sk_", "rk_"))
        try:
            stripe.check(key)
        except stripe.StripeError as exc:
            raise forms.ValidationError(str(exc)) from None
        return key

    def clean_webhook_secret(self):
        return self._kept("webhook_secret", ("whsec_",))

    def save(self):
        self.own.stripe_secret_key = self.cleaned_data["secret_key"]
        self.own.stripe_webhook_secret = self.cleaned_data["webhook_secret"]
        self.own.save(update_fields=["stripe_secret_key", "stripe_webhook_secret"])


class AccountingForm(forms.Form):
    """Where things go in the books. *choices* is what is there now."""

    since = forms.DateField(
        label="Send invoices from",
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
        help_text="Older ones are left out, and so are their payments. Pick a day from which "
        "nothing was entered over there by hand.",
    )

    def __init__(self, *args, connection, choices, **kwargs):
        super().__init__(*args, **kwargs)
        self.connection, maps = connection, connection.maps
        qbo = connection.provider == "qbo"
        items = [("", "Choose one"), *choices["items"]]
        self.fields["item"] = forms.ChoiceField(
            label="Product or service for invoice lines" if qbo else "Account for invoice lines",
            choices=items,
        )
        self.fields["bank"] = forms.ChoiceField(
            label="Payments go to",
            choices=[("", "Undeposited funds" if qbo else "Choose one"), *choices["banks"]],
            required=not qbo,
        )
        self.initial = {
            "since": connection.since or timezone.localdate(),
            "item": maps.get("item"),
            "bank": maps.get("bank"),
        }
        self.rates, self.sold = {}, {}
        if choices["taxes"] is not None:
            codes = [("", "Choose one"), *((code, name) for code, name, _ in choices["taxes"])]
            for percent in self._percents():
                key = percent_key(percent)
                same = [code for code, _, rate in choices["taxes"] if rate == float(percent)]
                name = f"tax_{key.replace('.', '_')}"
                self.rates[name] = key
                self.fields[name] = forms.ChoiceField(label=f"Tax of {key}%", choices=codes)
                known = (maps.get("tax") or {}).get(key)
                self.initial[name] = known or (same[0] if len(same) == 1 else "")
        for item in CatalogItem.objects.filter(active=True):
            name = f"sold_{item.pk}"
            self.sold[name] = str(item.pk)
            self.fields[name] = forms.ChoiceField(
                label=item.name, choices=[("", "As above"), *items[1:]], required=False
            )
            self.initial[name] = (maps.get("items") or {}).get(str(item.pk))
        _style(self.fields)

    @staticmethod
    def _percents():
        used = InvoiceLine.objects.order_by().values_list("tax_rate", flat=True).distinct()
        return sorted({Decimal(0), *TaxRate.objects.values_list("percent", flat=True), *used})

    def main_fields(self):
        return [self[name] for name in ("since", "item", "bank", *self.rates)]

    def item_fields(self):
        return [self[name] for name in self.sold]

    def save(self):
        data = self.cleaned_data
        self.connection.since = data["since"]
        self.connection.maps = {
            "item": data["item"],
            "bank": data["bank"],
            "tax": {key: data[name] for name, key in self.rates.items()},
            "items": {key: data[name] for name, key in self.sold.items() if data[name]},
        }
        self.connection.save(update_fields=["since", "maps"])


class VoidForm(forms.Form):
    reason = forms.CharField(label="Why", max_length=300)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style(self.fields)


class ContractForm(forms.ModelForm):
    #: What only means something for these kinds. The page hides the rest, and
    #: whatever is sent for it anyway is not kept.
    ONLY = {
        "included_hours": [Contract.RETAINER],
        "rollover_unused": [Contract.RETAINER],
        "block_hours": [Contract.BLOCK],
        "monthly_fee": [Contract.RETAINER, Contract.FIXED],
        "hourly_rate": [Contract.RETAINER, Contract.BLOCK],
    }
    #: What a contract of a kind cannot do without.
    NEEDS = {
        Contract.RETAINER: "included_hours",
        Contract.BLOCK: "block_hours",
        Contract.FIXED: "monthly_fee",
    }

    class Meta:
        model = Contract
        fields = [
            "title",
            "kind",
            "start",
            "end",
            "renews_for",
            "notice_days",
            "included_hours",
            "rollover_unused",
            "block_hours",
            "monthly_fee",
            "hourly_rate",
            "billing_day",
            "sla_policy",
        ]
        widgets = {
            name: forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d")
            for name in ("start", "end")
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        contract = self.instance
        policies = SLAPolicy.objects.for_org(contract.organization).filter(active=True)
        self.fields["sla_policy"].queryset = policies
        for name in self.ONLY:
            self.fields[name].required = False
        if contract.status == Contract.ACTIVE:
            # Hours were counted from that day on.
            self.fields["kind"].disabled = self.fields["start"].disabled = True
        if contract.pk is None:
            self.initial["start"] = timezone.localdate()
            self.initial["hourly_rate"] = CompanyProfile.of(contract.organization).hourly_rate
        _shorten(self.initial, "included_hours", "block_hours")
        _style(self.fields)

    def clean(self):
        data = super().clean()
        kind = data.get("kind")
        for name, kinds in self.ONLY.items():
            nothing = False if name == "rollover_unused" else 0
            if kind not in kinds:
                data[name] = nothing
                self.errors.pop(name, None)
            elif name not in self.errors and data.get(name) is None:
                data[name] = nothing
        needed = self.NEEDS.get(kind)
        if needed and needed not in self.errors and not data[needed]:
            self.add_error(needed, "Fill this in.")
        start, end, renews = data.get("start"), data.get("end"), data.get("renews_for")
        if start and end and end < start:
            self.add_error("end", "It cannot end before it starts.")
        if renews and "end" not in self.errors and not end:
            self.add_error("end", "It needs a last day to renew after.")
        if renews and kind == Contract.BLOCK:
            self.add_error("renews_for", "A block does not renew: start a new one instead.")
        return data


class CatalogForm(forms.ModelForm):
    class Meta:
        model = CatalogItem
        fields = ["name", "kind", "unit_price", "tax_rate", "active", "description"]
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}
        help_texts = {"description": "What a quote says. Leave it empty to use the name."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style(self.fields)


class TaxRateForm(forms.ModelForm):
    class Meta:
        model = TaxRate
        fields = ["name", "percent", "is_default"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        _style(self.fields)


MAX_LOGO = 2 * 1024 * 1024


class SettingsForm(forms.ModelForm):
    new_logo = forms.FileField(
        label="Logo", required=False, help_text="PNG, JPEG or WebP, up to 2 MB."
    )
    remove_logo = forms.BooleanField(label="Remove the logo", required=False)

    class Meta:
        model = CrmSettings
        fields = [
            "name",
            "email",
            "phone",
            "tax_id",
            "payment_terms_days",
            "quote_valid_days",
            "reminder_days",
            "bill_time_from",
            "address",
            "payment_details",
            "default_terms",
        ]
        widgets = {
            "bill_time_from": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "address": forms.Textarea(attrs={"rows": 3}),
            "payment_details": forms.Textarea(attrs={"rows": 3}),
            "default_terms": forms.Textarea(attrs={"rows": 8}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.instance.logo:
            del self.fields["remove_logo"]
        _style(self.fields)
        self.fields["new_logo"].widget.attrs["accept"] = "image/png,image/jpeg,image/webp"

    def clean_new_logo(self):
        """The picture drawn again as a small PNG: nothing else in the file is kept."""
        upload = self.cleaned_data["new_logo"]
        if not upload:
            return None
        if upload.size > MAX_LOGO:
            raise forms.ValidationError("Use a picture of 2 MB or less.")
        try:
            image = Image.open(upload, formats=["PNG", "JPEG", "WEBP"])
            # The size is in the header. A small file can hold a picture that
            # would fill the memory, so look before decoding it.
            if image.width * image.height > 25_000_000:
                raise forms.ValidationError("Use a picture with fewer pixels.")
            image = image.convert("RGBA")
        except (UnidentifiedImageError, OSError, ValueError, SyntaxError) as exc:
            raise forms.ValidationError("That is not a picture we can read.") from exc
        image.thumbnail((900, 300))
        png = io.BytesIO()
        image.save(png, "PNG", optimize=True)
        return png.getvalue()

    def save(self, commit=True):
        if self.cleaned_data.get("new_logo"):
            self.instance.logo = self.cleaned_data["new_logo"]
        elif self.cleaned_data.get("remove_logo"):
            self.instance.logo = b""
        return super().save(commit)


class AnswerForm(forms.Form):
    """The client's decision: a name and a yes to the terms, or a reason."""

    decision = forms.ChoiceField(choices=[("accept", "Accept"), ("decline", "Decline")])
    name = forms.CharField(label="Your full name", max_length=150)
    agree = forms.BooleanField(label="I agree to the terms", required=False)
    reason = forms.CharField(
        label="Why not? (optional)",
        max_length=500,
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, by_staff=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.by_staff = by_staff
        if by_staff:
            del self.fields["agree"]
            self.fields["name"].label = "Who told you"
            self.fields["reason"].label = "How, or why not"
        _style(self.fields)

    def clean(self):
        data = super().clean()
        if data.get("decision") == "accept" and not self.by_staff and not data.get("agree"):
            self.add_error("agree", "Tick this to accept the quote.")
        return data


class ClientReportForm(forms.ModelForm):
    parts = forms.MultipleChoiceField(
        choices=list(ClientReport.PARTS.items()), widget=forms.CheckboxSelectMultiple
    )
    charts = forms.MultipleChoiceField(required=False, widget=forms.CheckboxSelectMultiple)
    recipients = forms.CharField(
        label="Email addresses",
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="One on each line. Each person gets their own email.",
    )

    class Meta:
        model = ClientReport
        fields = [
            "organization",
            "name",
            "intro",
            "parts",
            "charts",
            "recipients",
            "day_of_month",
            "enabled",
        ]
        widgets = {"intro": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, companies, charts, **kwargs):
        super().__init__(*args, **kwargs)
        company = self.fields["organization"]
        company.queryset, company.label = companies.order_by("name"), "Which client?"
        company.empty_label = "Choose a client"
        company.widget.attrs["data-pick"] = ""
        self.fields["name"].label = "What is it called?"
        self.fields["name"].help_text = "They see this at the top and in the subject."
        self.fields["day_of_month"].label = "Which day of the month?"
        self.fields["day_of_month"].help_text = "At 7 in the morning, about the month before."
        self.fields["enabled"].label = "Send it every month"
        self.fields["charts"].choices = [(kind, entry["title"]) for kind, entry in charts.items()]
        if self.instance.pk:
            self.initial["recipients"] = "\n".join(self.instance.recipients)
        _style(self.fields)

    def clean_recipients(self):
        text = self.cleaned_data["recipients"]
        found = split_recipients(text)
        wrong = [address for address in found if not is_email(address)]
        if wrong:
            raise ValidationError(f"Not an email address: {', '.join(wrong)}.")
        if len(found) > ClientReport.MAX_RECIPIENTS:
            raise ValidationError(f"At most {ClientReport.MAX_RECIPIENTS} addresses.")
        return found

    def clean(self):
        data = super().clean()
        company, people = data.get("organization"), data.get("recipients")
        if company and people:
            # A slip here would tell one client about another.
            others = (
                User.objects.filter(role="customer")
                .annotate(address=Lower("email"))
                .filter(address__in=[address.lower() for address in people])
                .exclude(organization=company)
            )
            wrong = sorted({person.email for person in others})
            if wrong:
                self.add_error("recipients", f"They belong to another client: {', '.join(wrong)}.")
        return data

    def save(self, commit=True):
        if "enabled" in self.changed_data and self.instance.enabled:
            self.instance.active_since = timezone.now()
        return super().save(commit)
