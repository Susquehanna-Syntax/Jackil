"""The sections of an area of the app: Tickets, Activity and Audit log, for one.

They are listed under the area's name in the sidebar and, where the pages are
equals, as tabs on the page. Both come from here, so they never disagree. Each
page checks for itself who may open it; this only leaves out what would refuse.
"""

from django import template
from django.urls import reverse
from django.utils.translation import gettext as _

from apps.crm.templatetags.crm_tags import crm_tabs
from apps.items.permissions import can_manage_kinds
from apps.projects.permissions import can_admin_projects

register = template.Library()

#: The areas, and the URL namespaces whose pages belong to them.
AREAS = {
    "tickets": ("tickets",),
    "wiki": ("wiki",),
    "projects": ("projects",),
    "clients": ("crm",),
    "items": ("items",),
    "reports": ("reports", "timetracking", "client_reports"),
    "help": ("help", "portals", "console:portal"),
}


def _is_in(here, area):
    """Whether the open page is one of *area*: by its namespace, or for pages kept
    with the settings by how their name starts."""
    name = here.view_name or ""
    return any(here.namespace == own or name.startswith(f"{own}_") for own in AREAS[area])


def _pages(context, area):
    """The pages of *area* this person can open, as (address name, words)."""
    user = context["request"].user
    if area == "tickets":
        yield "tickets:ticket_list", _("All tickets")
        if "audit_log" in context.get("business_features", ()):
            yield "tickets:activity_log", _("Activity")
            yield "tickets:audit_log", _("Audit log")
    elif area == "wiki":
        yield "wiki:home", _("Home")
        yield "wiki:tree", _("All pages")
        if user.role == "admin":
            yield "wiki:template_list", _("Templates")
    elif area == "projects":
        yield "projects:project_list", _("All projects")
        if can_admin_projects(user):
            yield "projects:rates", _("Rates")
    elif area == "items":
        yield "items:item_list", _("All items")
        if can_manage_kinds(user):
            yield "items:kind_list", _("Kinds")
    elif area == "help" and user.role == "admin":
        yield "help:home", _("Help center")
        yield "console:portal_list", _("All help centers")
    elif area == "reports":
        yield "reports:reports_home", _("Saved reports")
        if context["has_crm"]():
            yield "client_reports:list", _("Client reports")
        if "timetracking" in context.get("enabled_features", ()):
            yield "timetracking:report", _("Time report")


@register.simple_tag(takes_context=True)
def sections(context, area):
    """The sections of *area*, for partials/tab_bar.html, the open one marked."""
    if area == "clients":
        return crm_tabs(context)
    here = context["request"].resolver_match
    found = [
        {"label": words, "url": reverse(name), "active": bool(here) and here.view_name == name}
        for name, words in _pages(context, area)
    ]
    # /help/ leads to a help center, which has an address of its own.
    if area == "help" and found and here and here.namespace == "portals":
        found[0]["active"] = True
    # Inside a project, its own tabs take the place of what is about them all.
    if area == "projects" and context.get("shell_tabs"):
        return [found[0], *context["shell_tabs"]]
    return found


@register.inclusion_tag("partials/sidebar_subs.html", takes_context=True)
def area_sections(context, area):
    """The sections of *area* under its name in the sidebar, open when you are there."""
    here = context["request"].resolver_match
    found = sections(context, area)
    return {
        "area": area,
        "sections": found if len(found) > 1 else [],
        "open": bool(here) and _is_in(here, area),
        # From a page that is not a section itself, an editor for one, a link is
        # an ordinary one: such a page may have something to ask before you go.
        "swap": any(section["active"] for section in found),
    }
