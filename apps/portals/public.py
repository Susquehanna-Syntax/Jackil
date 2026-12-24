"""The pages of a help center (a portal).

A customer signs in to read one, unless the portal is public: then anyone with
its address can, as a *visitor*. A visitor gets the published guides of the
sections it shows and the names of its forms, and nothing about anybody.

The link of a help center opens a page of its own, without Jackil's sidebar, also
for somebody signed in. Inside Jackil, ``/help/`` shows the default one beside the
sidebar, and there (and from the list of help centers) an admin arranges it.

A portal home has the help center's shape — spaces of published wiki pages plus
a search — narrowed to what one portal offers: its spaces, its request forms,
the customer's own open tickets. Articles stay at ``/help/a/<slug>/``.
"""

import json
from functools import wraps

from django.contrib.auth import SESSION_KEY
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import AnonymousUser
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.db.models import Count, F, Q, Value
from django.db.models.functions import Replace
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import urlencode
from django.views.decorators.http import require_POST

from apps.tenancy.access import by_link
from apps.tenancy.addresses import customer_url
from apps.tickets.models import Ticket
from apps.ui.visitors import answer_visitor
from apps.wiki.markdown import render as render_markdown
from apps.wiki.models import Page, Space

from .models import Portal
from .service import form_choices, styling_enabled
from .status import status_embeds

CLOSED_STATUSES = ["resolved", "closed"]
#: Guides a help section shows on the home before "All N guides".
SECTION_GUIDES = 3
#: Hits per group in the live search under the hero.
SUGGEST_LIMIT = 6
#: Visitors' requests in a minute from one address. More than for a quote: the
#: search asks while they type, and an office shares one address.
VISITS_PER_MINUTE = 300


def _is_staff(user):
    return getattr(user, "role", None) in ("agent", "admin")


def _own_portal(request, slug):
    """The portal for somebody signed in to its organization, or None."""
    if not request.user.is_authenticated or request.organization is None:
        return None
    portal = Portal.objects.for_org(request.organization).filter(slug=slug).first()
    # A draft is a preview for staff and no such page for everyone else.
    if portal and (portal.is_published or _is_staff(request.user)):
        return portal
    return None


def _public_portal(request, slug):
    """The portal when anyone may read it, or None."""
    portal = Portal.objects.filter(slug=slug, is_published=True, is_public=True).first()
    # On one organization's address there are no other's portals.
    if portal and request.addressed_organization in (None, portal.organization):
        return portal
    return None


def shown_to_visitors(page) -> bool:
    """Whether some public help center shows this published *page*."""
    public = Portal.objects.for_org(page.space.organization).filter(
        is_published=True, is_public=True
    )
    return any(page.space_id in _space_ids(portal) for portal in public)


def help_center_page(view):
    """A page of a help center; the view gets the portal instead of its slug.

    Whoever is not signed in where it belongs sees a public one as a visitor, for
    this one request: they stay signed in elsewhere."""

    @wraps(view)
    def wrapped(request, slug, **kwargs):
        portal = _own_portal(request, slug)
        if portal is not None:
            return view(request, portal, **kwargs)
        portal = _public_portal(request, slug)
        if portal is not None:
            request.user, request.organizations = AnonymousUser(), []
            request.organization = None
            return answer_visitor(
                request, lambda: view(request, portal, **kwargs), VISITS_PER_MINUTE
            )
        # The same answer whether it is private or not there at all.
        if SESSION_KEY in request.session:
            raise Http404("No such help center.")
        return redirect_to_login(request.get_full_path())

    return by_link(wrapped)


def _reader(request):
    """Whom a text is drawn for: a visitor gets no links into Jackil."""
    return request.user if request.user.is_authenticated else None


def _with_addresses(portal, pages):
    """*pages* as a list, each knowing its address in this help center."""
    pages = list(pages)
    for page in pages:
        page.href = (
            reverse("portals:portal_article", args=[portal.slug, page.slug])
            if portal
            else reverse("help:article", args=[page.slug])
        )
    return pages


def published_default(organization):
    """The help center ``/help/`` shows, or None."""
    own = Portal.objects.for_org(organization)
    return own.filter(is_default=True, is_published=True).first()


def _space_ids(portal):
    """The spaces a portal shows: all of its organization's when it selected none."""
    chosen = list(portal.spaces.for_org(portal.organization))
    return [space.pk for space in chosen or Space.objects.for_org(portal.organization)]


def _pages(portal, *, internal):
    pages = Page.objects.filter(space_id__in=_space_ids(portal))
    return pages if internal else pages.filter(is_published_to_help_center=True)


def _styling(portal):
    if not styling_enabled():
        return None
    # Custom CSS is inlined into a <style> element: escape every "<" as the
    # CSS "\<" so it can never open a tag and close that element early.
    return {
        "tint": "lav" if portal.accent == "lavender" else portal.accent,
        "logo_url": portal.logo_url,
        "css": portal.custom_css.replace("<", "\\3c "),
    }


def _my_tickets(request, portal):
    if not request.user.is_authenticated or _is_staff(request.user):
        return None
    if portal is not None and not portal.show_my_tickets:
        return None
    mine = Ticket.objects.for_org(request.organization).filter(created_by=request.user)
    return mine.exclude(status__in=CLOSED_STATUSES)[:5]


def _ordered_spaces(portal, organization):
    """The help sections a portal pins, in the admin's order; a portal that
    pinned none shows every space of the organization with published guides."""
    spaces = list(portal.spaces.for_org(organization)) if portal is not None else []
    if spaces:
        rank = {pk: i for i, pk in enumerate(portal.space_order or [])}
        # The portal's own order first; a space it does not list goes after those.
        return sorted(spaces, key=lambda sp: (rank.get(sp.pk, len(rank)), sp.order, sp.name))
    return list(
        Space.objects.for_org(organization)
        .annotate(guides=Count("pages", filter=Q(pages__is_published_to_help_center=True)))
        .filter(guides__gt=0)
        .order_by("order", "name")
    )


def help_sections(portal, organization, *, in_app=False):
    """Per pinned space: its most-read published guides and how many it has."""
    sections = []
    for space in _ordered_spaces(portal, organization):
        guides = Page.objects.filter(space=space, is_published_to_help_center=True)
        sections.append(
            {
                "space": space,
                "tint": "lav" if space.icon_color in ("", "lavender") else space.icon_color,
                "guides": _with_addresses(
                    None if in_app else portal,
                    guides.order_by("-views", "order", "title")[:SECTION_GUIDES],
                ),
                "count": guides.count(),
            }
        )
    return sections


def pinned_forms(portal, organization):
    """``[(slug, name)]``: the portal's pinned forms in order, or every active
    form of the organization for the ``/help/`` page that has no portal."""
    choices = form_choices(organization)
    if portal is None:
        return choices
    names = dict(choices)
    return [(slug, names[slug]) for slug in portal.request_forms if slug in names]


def _frame(portal, in_app):
    """The page around it, and where its links lead: they stay inside Jackil, or on
    the help center's own page."""
    inside = in_app or portal is None
    slug = None if inside else [portal.slug]
    return {
        "shell": "base.html" if inside else "portals/standalone.html",
        # base.html draws no sidebar around a page of its own.
        "standalone": not inside,
        "home_url": reverse("help:home") if inside else reverse("portals:portal", args=slug),
        "search_url": reverse("help:home")
        if inside
        else reverse("portals:portal_search", args=slug),
        "suggest_url": reverse("help:suggest")
        if inside
        else reverse("portals:portal_suggest", args=slug),
    }


def _context(request, portal, query="", *, in_app=False):
    staff = in_app and getattr(request.user, "role", None) == "admin"
    organization = portal.organization if portal else request.organization
    forms = pinned_forms(portal, organization)
    pinned_slugs = {slug for slug, _ in forms}
    sections = help_sections(portal, organization, in_app=in_app)
    pinned_spaces = {entry["space"].pk for entry in sections}
    other_spaces = Space.objects.for_org(organization).exclude(pk__in=pinned_spaces)
    other_forms = [form for form in form_choices(organization) if form[0] not in pinned_slugs]
    return {
        "portal": portal,
        **_frame(portal, in_app),
        "public_url": customer_url(request, "portals:portal", slug=portal.slug)
        if staff and portal
        else "",
        "intro_html": render_markdown(
            portal.intro, user=_reader(request), organization=organization
        )
        if portal
        else "",
        "forms": forms,
        # A portal offers its own forms only (a department's portal must not
        # list another department's); /help/ with no portal offers every one.
        "all_forms": forms,
        "help": sections,
        "can_arrange": staff and portal is not None,
        "unpinned_forms": other_forms if staff else [],
        "unpinned_spaces": list(other_spaces) if staff else [],
        "my_tickets": _my_tickets(request, portal),
        "styling": _styling(portal) if portal else None,
        "status_embeds": status_embeds(portal) if portal and portal.vigil_status_pages else [],
        "query": query,
    }


def help_center_context(request):
    """The ``/help/`` page for a site with no published portal: the same
    Help center, offering every active form and every space with guides."""
    return _context(request, None, in_app=True)


def in_app_page(request, portal):
    """*portal* beside the sidebar: its home, or what a search or a section finds."""
    if request.GET.get("q", "").strip() or request.GET.get("space"):
        return _search_page(request, portal, in_app=True)
    return render(request, "portals/home.html", _context(request, portal, in_app=True))


def arrange_page(request, portal):
    """*portal* beside the sidebar, for an admin to arrange. Its search is its own."""
    ctx = _context(request, portal, in_app=True)
    urls = _frame(portal, False)
    ctx |= {key: urls[key] for key in ("home_url", "search_url", "suggest_url")}
    return render(request, "portals/home.html", ctx)


@help_center_page
def portal_home(request, portal):
    ctx = _context(request, portal, request.GET.get("q", "").strip())
    return render(request, "portals/home.html", ctx)


@help_center_page
def portal_search(request, portal):
    return _search_page(request, portal)


def _search_page(request, portal, *, in_app=False):
    """What matches, or with ?space= every guide of one help section."""
    pages = _pages(portal, internal=_is_staff(request.user))
    query = request.GET.get("q", "").strip()
    space_id = request.GET.get("space", "")
    ctx = _context(request, portal, query, in_app=in_app)
    if space_id.isdecimal() and len(space_id) < 19:
        space = get_object_or_404(Space, pk=space_id, pk__in=_space_ids(portal))
        pages = pages.filter(space=space, is_published_to_help_center=True)
        ctx["section"] = space
    elif not portal.show_search:
        raise Http404("This portal has no search.")
    else:
        pages = pages.filter(
            Q(title__icontains=query) | Q(summary__icontains=query) | Q(body__icontains=query)
        )
    ctx["results"] = _with_addresses(None if in_app else portal, pages.select_related("space")[:50])
    ctx["total"] = len(ctx["results"])
    ctx["search_page"] = True
    return render(request, "portals/search.html", ctx)


@help_center_page
def portal_article(request, portal, article):
    """A guide, inside the help center it was opened from."""
    pages = _pages(portal, internal=False)
    page = get_object_or_404(pages.select_related("space", "author"), slug=article)
    if request.user.is_authenticated:
        Page.objects.filter(pk=page.pk).update(views=F("views") + 1)
    shown = [each for each in page.ancestors() if each.is_published_to_help_center]
    children = pages.filter(parent=page).order_by("order", "title", "pk")
    context = {
        "page": page,
        "portal": portal,
        **_frame(portal, False),
        "styling": _styling(portal),
        "ancestors": _with_addresses(portal, shown),
        "children": _with_addresses(portal, children),
        "html": render_markdown(page.body, user=_reader(request), organization=portal.organization),
    }
    return render(request, "help/article.html", context)


@login_required
def default_portal(request):
    portal = published_default(request.organization)
    if portal is None:
        raise Http404("No published default portal.")
    return redirect("portals:portal", slug=portal.slug)


def suggestions(request, portal=None, *, in_app=False):
    """What the hero search finds as you type: guides first, then forms.
    Customers only ever get published guides."""
    query = request.GET.get("q", "").strip()[:100]
    if len(query) < 2:
        return JsonResponse({"guides": [], "forms": []})
    organization = portal.organization if portal else request.organization
    spaces = (
        [entry["space"].pk for entry in help_sections(portal, organization)] if portal else None
    )
    # "wifi" should find "Wi-Fi": compare titles with their hyphens taken out too.
    squashed = query.replace("-", "")
    guides = (
        Page.objects.for_org(organization)
        .filter(is_published_to_help_center=True)
        .annotate(bare_title=Replace("title", Value("-"), Value("")))
        .filter(
            Q(title__icontains=query)
            | Q(bare_title__icontains=squashed)
            | Q(summary__icontains=query)
            | Q(body__icontains=query)
        )
    )
    if spaces is not None:
        guides = guides.filter(space_id__in=spaces)
    forms = [
        {
            "name": name,
            "url": reverse("tickets:ticket_create") + "?" + urlencode({"form": form_slug}),
        }
        for form_slug, name in pinned_forms(portal, organization)
        if query.lower() in name.lower()
    ][:SUGGEST_LIMIT]
    return JsonResponse(
        {
            "guides": [
                {"title": page.title, "space": page.space.name, "url": page.href}
                for page in _with_addresses(
                    None if in_app else portal,
                    guides.select_related("space").order_by("-views", "title")[:SUGGEST_LIMIT],
                )
            ],
            "forms": forms,
        }
    )


@help_center_page
def suggest(request, portal):
    return suggestions(request, portal)


@login_required
@require_POST
def save_pins(request, slug):
    """Admins arrange a portal's home: which forms and help sections are pinned,
    and in what order. Writes the same fields the portal settings page edits,
    so it carries the same rule as that page: admins only."""
    if getattr(request.user, "role", None) != "admin":
        raise PermissionDenied
    portal = get_object_or_404(Portal.objects.for_org(request.organization), slug=slug)
    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        return JsonResponse({"error": "Send JSON."}, status=400)
    form_slugs = [str(x) for x in body.get("forms", []) if isinstance(x, str)]
    known = {slug for slug, _ in form_choices(request.organization)}
    space_ids = [int(x) for x in body.get("spaces", []) if str(x).isdigit()]
    spaces = list(Space.objects.for_org(request.organization).filter(pk__in=space_ids))
    portal.request_forms = [s for s in form_slugs if s in known]
    portal.space_order = [pk for pk in space_ids if any(sp.pk == pk for sp in spaces)]
    portal.save(update_fields=["request_forms", "space_order", "updated_at"])
    portal.spaces.set(spaces)
    return JsonResponse({"forms": portal.request_forms, "spaces": portal.space_order})
