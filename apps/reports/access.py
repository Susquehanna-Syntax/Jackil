"""Which report cards a user may add and see.

Cost cards need cost access, cost-per-point cards need rate access, and the
Satisfaction card needs SQSY Business (ratings are refused without it).
"""

from apps.projects.permissions import can_see_cost, can_see_rates
from config.features import feature_enabled

REFUSALS = {
    "cost": "you can't add cost cards.",
    "rates": "only admins can add cost-per-point cards.",
    "csat": "satisfaction cards are part of SQSY Business.",
}

HIDDEN_LABELS = {
    "cost": "Cost hidden",
    "rates": "Cost hidden",
    "csat": "Part of SQSY Business",
}


def may_use(entry, user) -> bool:
    needs = entry.get("needs")
    if needs == "cost":
        return can_see_cost(user)
    if needs == "rates":
        return can_see_rates(user)
    if needs == "csat":
        return feature_enabled("csat")
    return True
