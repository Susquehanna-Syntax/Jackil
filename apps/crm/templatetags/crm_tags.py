from django import template
from django.conf import settings

register = template.Library()

SYMBOLS = {"USD": "$", "CAD": "$", "AUD": "$", "EUR": "€", "GBP": "£", "JPY": "¥", "INR": "₹"}


@register.filter
def money(amount):
    """1234.5 as $1,234.50, in the currency this Jackil bills in."""
    code = settings.CRM_CURRENCY
    return f"{SYMBOLS.get(code, code + ' ')}{amount:,.2f}"
