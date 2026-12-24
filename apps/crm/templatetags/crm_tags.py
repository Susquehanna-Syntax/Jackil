from decimal import ROUND_HALF_UP, Decimal

from django import template
from django.conf import settings
from django.urls import reverse
from django.utils.html import format_html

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


#: The tabs of the CRM: the page behind each, and how the names of the pages that
#: belong to it begin.
TABS = [
    ("today", "Today", ("today", "follow_up", "activity")),
    ("company_list", "Companies", ("company", "contact")),
    ("deal_list", "Deals", ("deal", "pipeline", "forecast")),
    ("quote_list", "Quotes", ("quote", "catalog")),
    ("contract_list", "Contracts", ("contract",)),
    ("invoice_list", "Invoices", ("invoice", "receivables", "payment")),
]


@register.simple_tag(takes_context=True)
def crm_tabs(context):
    """The tabs, with the one the reader is in marked. For the page and the sidebar."""
    here = context["request"].resolver_match
    name = here.url_name if here and here.namespace == "crm" else ""
    return [
        {
            "label": label,
            "url": reverse(f"crm:{page}"),
            # A tuple of beginnings: any of them will do.
            "active": name.startswith(beginnings),
        }
        for page, label, beginnings in TABS
    ]


@register.simple_tag(takes_context=True)
def sort_by(context, key, label, css=""):
    """A heading that sorts its table: once up, then down. The rest of the address stays."""
    now = context.get("sort", "")
    query = context["request"].GET.copy()
    query["sort"] = f"-{key}" if now == key else key
    query.pop("page", None)
    state = {key: "ascending", f"-{key}": "descending"}.get(now)
    return format_html(
        '<th class="{}"{}><a class="sort-by" href="?{}" data-swap>{}</a></th>',
        css,
        format_html(' aria-sort="{}"', state) if state else "",
        query.urlencode(),
        label,
    )


@register.filter
def at(words, key):
    """What *words* has under *key*, which a template cannot look up by itself."""
    return words.get(key, "")
