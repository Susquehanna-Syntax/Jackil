import datetime
from decimal import Decimal, InvalidOperation

from .models import RequestForm, TicketFieldValue


def active_forms(organization):
    own = RequestForm.objects.for_org(organization)
    return own.filter(is_active=True).prefetch_related("form_fields__field")


def get_form(slug, organization):
    return RequestForm.objects.for_org(organization).filter(slug=slug, is_active=True).first()


def _clean_field_raw(field, raw):
    """The posted text of one field; a checkbox is 'on' or empty."""
    if field.field_type == "checkbox":
        return "on" if raw else ""
    return (raw or "").strip()


def _clean_typed_field(field, cleaned):
    """Check a filled-in value by its field's type. Returns it with an error, or None."""
    if field.field_type == "number":
        try:
            finite = Decimal(cleaned).is_finite()  # "NaN" and "Infinity" parse too
        except InvalidOperation:
            finite = False
        if not finite:
            return cleaned, "Enter a number."
    elif field.field_type == "dropdown":
        if cleaned not in field.choice_list:
            return cleaned, "Pick one of the listed options."
    elif field.field_type == "date":
        try:
            cleaned = datetime.date.fromisoformat(cleaned).isoformat()
        except ValueError:
            return cleaned, "Enter a date as YYYY-MM-DD."
    return cleaned, None


def clean_field_values(form, post_data):
    """Validate the submitted ``cf_<key>`` values of a request form.

    Returns ``(values, errors)``: ``values`` maps each field to its cleaned
    string, ``errors`` maps each field's label to the message explaining why
    its value was refused. Nothing is written here — see
    :func:`save_cleaned_values`.
    """
    values = {}
    errors = {}
    for field in form.ordered_fields():
        raw = post_data.get(f"cf_{field.key}", "")
        cleaned = _clean_field_raw(field, raw)
        if not cleaned:
            if field.required:
                errors[field.label] = "This field is required."
            values[field] = cleaned
            continue

        cleaned, error = _clean_typed_field(field, cleaned)
        if error is not None:
            errors[field.label] = error
        values[field] = cleaned
    return values, errors


def save_cleaned_values(ticket, values):
    """Write already-cleaned field values for a ticket."""
    for field, cleaned in values.items():
        TicketFieldValue.objects.update_or_create(
            ticket=ticket, field=field, defaults={"value": cleaned}
        )


def save_field_values(ticket, form, post_data):
    """Persist submitted custom-field values for a ticket. Field inputs are named
    ``cf_<key>``. Raises ``ValueError`` naming the refused fields when the
    submission is not valid; returns the saved values otherwise."""
    values, errors = clean_field_values(form, post_data)
    if errors:
        raise ValueError("; ".join(f"{label}: {msg}" for label, msg in errors.items()))
    save_cleaned_values(ticket, values)
    return values
