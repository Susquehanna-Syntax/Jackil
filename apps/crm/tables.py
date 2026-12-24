"""What the tables of the CRM can be searched and sorted by. The tabs of the CRM and
the tabs of a company show the same tables, so both ask here."""

from dataclasses import dataclass

from django.db.models import F, Q
from django.db.models.functions import Lower


@dataclass(frozen=True)
class Table:
    #: The fields the search box looks in.
    search: tuple
    #: ?sort= -> what to order by. "-name" is the same the other way around.
    sorts: dict


COMPANY = Lower("organization__name")

DEALS = Table(
    search=("title", "organization__name"),
    sorts={
        "name": Lower("title"),
        "company": COMPANY,
        "stage": F("stage__order"),
        "worth": F("amount_one_time") + F("amount_monthly") * 12,
        "close": F("expected_close"),
    },
)
QUOTES = Table(
    search=("title", "number", "organization__name"),
    sorts={
        "name": Lower("title"),
        "company": COMPANY,
        "status": F("status"),
        "until": F("valid_until"),
        "total": F("subtotal_one_time") + F("tax_one_time") + F("subtotal_monthly") * 12,
    },
)
CONTRACTS = Table(
    search=("title", "number", "organization__name"),
    sorts={
        "name": Lower("title"),
        "company": COMPANY,
        "status": F("status"),
        "end": F("end"),
    },
)
INVOICES = Table(
    search=("number", "organization__name"),
    sorts={
        "name": F("number"),
        "company": COMPANY,
        "status": F("status"),
        "due": F("due_date"),
        "total": F("subtotal") + F("tax"),
    },
)


def arrange(request, rows, table):
    """*rows* as the address asks for them: ``(rows, context)``. Without a sort they
    keep the order they have."""
    words, sort = request.GET.get("q", "").strip(), request.GET.get("sort", "")
    if words:
        found = Q()
        for field in table.search:
            found |= Q(**{f"{field}__icontains": words})
        rows = rows.filter(found)
    by = table.sorts.get(sort.removeprefix("-"))
    if by is None:
        sort = ""
    else:
        # Rows without a value come last both ways.
        order = by.desc(nulls_last=True) if sort.startswith("-") else by.asc(nulls_last=True)
        rows = rows.order_by(order, "-pk")
    return rows, {"q": words, "sort": sort}
