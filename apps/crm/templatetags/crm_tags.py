from decimal import ROUND_HALF_UP, Decimal

from django import template
from django.conf import settings

register = template.Library()

SYMBOLS = {"USD": "$", "CAD": "$", "AUD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "INR": "₹"}


@register.filter
def money(amount):
    """1234.5 as $1,234.50, in the currency this Jackil bills in."""
    code = settings.CRM_CURRENCY
    sign = "-" if amount < 0 else ""
    return f"{sign}{SYMBOLS.get(code, code + ' ')}{abs(amount):,.2f}"


@register.filter
def plain(number):
    """2.500 as 2.5, and 10.00 as 10."""
    return f"{number.normalize():f}"


@register.filter
def hours(minutes):
    """450 minutes as 7.5."""
    return plain((Decimal(minutes) / 60).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
