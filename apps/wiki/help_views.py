"""Views for the customer help center: the pages published to it.

The KB's help center is retired; these are its successors, reading wiki pages.
Customers never see an internal page, a link panel or a resolved Dynamic Link —
the renderer decides that from ``request.user``, and nothing here adds one.
"""

from django.contrib.auth.decorators import login_required
from django.db.models import F, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from .markdown import render as render_markdown
from .models import Page


def _published(request):
    own = Page.objects.for_org(request.organization)
    return own.filter(is_published_to_help_center=True)


def _visible_to(request):
    """Everything published; staff additionally see the internal pages."""
    if getattr(request.user, "role", None) in ("agent", "admin"):
        return Page.objects.for_org(request.organization)
    return _published(request)


@login_required
def home(request):
    """The default help center beside the sidebar, or everything published when
    there is none."""
    from apps.portals.public import in_app_page, published_default

    portal = published_default(request.organization)
    if portal is not None:
        return in_app_page(request, portal)
    query = request.GET.get("q", "").strip()
    if query:
        results = _visible_to(request).filter(
            Q(title__icontains=query) | Q(summary__icontains=query) | Q(body__icontains=query)
        )[:50]
        ctx = {
            "query": query,
            "results": results,
            "total": results.count(),
            "spaces": [],
        }
    else:
        from apps.portals.public import help_center_context

        return render(request, "help/home.html", help_center_context(request))
    return render(request, "help/home.html", ctx)


@login_required
def article(request, slug):
    page = get_object_or_404(_published(request).select_related("space", "author"), slug=slug)
    Page.objects.filter(pk=page.pk).update(views=F("views") + 1)
    ancestors = [each for each in page.ancestors() if each.is_published_to_help_center]
    children = page.children.filter(is_published_to_help_center=True).order_by(
        "order", "title", "pk"
    )
    return render(
        request,
        "help/article.html",
        {
            "page": page,
            "shell": "base.html",
            "home_url": reverse("help:home"),
            "ancestors": ancestors,
            "html": render_markdown(
                page.body, user=request.user, organization=request.organization
            ),
            "children": children,
        },
    )


@login_required
def legacy(request, slug):
    """Old ``/help/<slug>/`` links: keep resolving, at the article's new URL."""
    page = Page.objects.for_org(request.organization).filter(slug=slug).first()
    if page is None:
        raise Http404("No such page.")
    if page.is_published_to_help_center:
        return redirect("help:article", slug=page.slug, permanent=True)
    # An internal page is 404 to anyone but staff, exactly like a missing one,
    # so the answer never tells a customer which internal pages exist.
    if getattr(request.user, "role", None) not in ("agent", "admin"):
        raise Http404("No such page.")
    return redirect("wiki:page_detail", slug=page.slug, permanent=True)


@login_required
def suggest(request):
    """The search under the title of the ``/help/`` page."""
    from apps.portals.public import published_default, suggestions

    return suggestions(request, published_default(request.organization), in_app=True)
