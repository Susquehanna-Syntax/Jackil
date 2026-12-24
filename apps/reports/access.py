"""Which report cards a user may add and see.

Cost cards need cost access, cost-per-point cards need rate access, and the
Satisfaction card needs SQSY Business (ratings are refused without it). CRM
cards need the CRM, and a report of the consultancy itself.
"""

from apps.licensing.gates import crm_figures_for
from apps.projects.permissions import can_see_cost, can_see_rates
from config.features import feature_enabled

REFUSALS = {
    "cost": "you can't add cost cards.",
    "rates": "only admins can add cost-per-point cards.",
    "csat": "satisfaction cards are part of SQSY Business.",
    "crm": "CRM cards are for people who work with the CRM.",
}

HIDDEN_LABELS = {
    "cost": "Cost hidden",
    "rates": "Cost hidden",
    "csat": "Part of SQSY Business",
    "crm": "Only for people who work with the CRM",
}


def may_use(entry, user, organization) -> bool:
    """Whether *user* may have this card on a report of *organization*."""
    needs = entry.get("needs")
    if needs == "cost":
        return can_see_cost(user)
    if needs == "rates":
        return can_see_rates(user)
    if needs == "csat":
        return feature_enabled("csat")
    if needs == "crm":
        return crm_figures_for(user, organization)
    return True
