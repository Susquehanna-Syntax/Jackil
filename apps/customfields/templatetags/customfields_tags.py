from decimal import Decimal, InvalidOperation

from django import template

register = template.Library()


@register.filter
def cf_value(values, field):
    """The submitted answer for ``field``, from a dict keyed by CustomField.

    A numeric answer is handed back as a number: the input is
    ``type="number"``, whose raw string ("3") renders an empty box.
    """
    if not values:
        return ""
    value = values.get(field, "")
    if getattr(field, "field_type", "") == "number":
        try:
            return Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            return value
    return value
