"""The wiki screens: spaces, the page tree, the editor, versions.

Staff-only for now (agents and admins); customers read published pages
through the help centre, which is phase 03's surface.
"""

import difflib
import json

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import SESSION_KEY
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.http import FileResponse, Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.html import escape, mark_safe

from apps.tenancy.access import by_link, staff_of
from apps.ui.live import render_live
from apps.wiki.files import INLINE_IMAGE_TYPES, SAFE_HEADERS, sniff_image

from .links import plain_excerpt, without_title
from .markdown import render as render_markdown
from .models import Page, PageAttachment, PageTemplate, Space
from .service import (
    backlinks_for,
    move_branch,
    needs_attention,
    neighbours,
    page_tree,
    save_page_links,
    save_version,
)

#: Pages a space card lists on the wiki home before "All N pages".
CARD_PAGES = 3
#: Search hits the wiki home shows.
SEARCH_LIMIT = 30


def _card_line(page) -> str:
    """One line under a page's title: its summary, else the start of its body."""
    return page.summary or without_title(plain_excerpt(page.body, 110), page.title)


#: The colours a space icon may take — the same set Items offers.
SPACE_COLOURS = ["lavender", "sky", "mint", "peach", "lemon", "rose", "coral"]

#: The body box's ceiling. Well past what the renderer shows in full; the
#: editor refuses anything longer rather than saving a page that lies about
#: its own contents.
MAX_BODY = 1_000_000


def _max_attachment_size():
    return getattr(settings, "MAX_ATTACHMENT_SIZE", 25 * 1024 * 1024)


def _staff_or_403(request):
    if getattr(request.user, "role", None) not in ("agent", "admin"):
        raise PermissionDenied


def _spaces(request):
    return Space.objects.for_org(request.organization)


def _pages(request):
    return Page.objects.for_org(request.organization)


def _is_admin(request):
    return getattr(request.user, "role", None) == "admin"


def _tree(space, current=None):
    """The space's pages as pre-rendered nested ``<li>`` items.

    Django templates cannot recurse without a template per level, and two
    of these screens want the same tree; depth is carried per row so one
    flat walk becomes the nesting.
    """
    children: dict[int | None, list[Page]] = {}
    for page in space.pages.all().order_by("order", "title", "pk"):
        children.setdefault(page.parent_id, []).append(page)

    def item(page: Page) -> str:
        nested = "".join(item(child) for child in children.get(page.pk, []))
        current_cls = ' class="current"' if current is not None and page.pk == current.pk else ""
        return (
            f'<li><a href="{page.get_absolute_url()}"{current_cls}>'
            f"{escape(page.title)}</a>"
            f"{f'<ul>{nested}</ul>' if nested else ''}</li>"
        )

    html = "".join(item(page) for page in children.get(None, []))
    return mark_safe(html)


def _people(request):
    """Who can own a page: the agents and admins."""
    return staff_of(request.organization).filter(is_active=True).order_by("username")


def _parents_of(space, page):
    if space is None:
        return []
    return list(space.pages.exclude(pk=page.pk).order_by("title"))


@login_required
def home(request):
    _staff_or_403(request)
    q = request.GET.get("q", "").strip()[:100]
    cards = []
    for space in _spaces(request):
        pages = list(space.pages.order_by("-updated_at")[:CARD_PAGES])
        cards.append(
            {
                "space": space,
                "pages": [(page, _card_line(page)) for page in pages],
                "count": space.pages.count(),
                "public": space.pages.filter(is_published_to_help_center=True).count(),
            }
        )
    results = []
    if q:
        hits = (
            _pages(request)
            .filter(Q(title__icontains=q) | Q(summary__icontains=q) | Q(body__icontains=q))
            .select_related("space")
            .order_by("-updated_at")[:SEARCH_LIMIT]
        )
        results = [(page, _card_line(page)) for page in hits]
    ctx = {
        "cards": cards,
        "space_count": len(cards),
        "page_count": _pages(request).count(),
        "public_count": _pages(request).filter(is_published_to_help_center=True).count(),
        "recent": _pages(request).select_related("space", "updated_by").order_by("-updated_at")[:6],
        "attention": needs_attention(request.organization),
        "can_manage_spaces": _is_admin(request),
        "q": q,
        "results": results,
    }
    return render_live(request, "wiki/home.html", "wiki/_home_results.html", ctx)


@login_required
def all_pages(request):
    """Every space's page tree on one page: the wiki's table of contents."""
    _staff_or_403(request)
    spaces = [{"space": space, "nodes": page_tree(space)} for space in _spaces(request)]
    return render(request, "wiki/all_pages.html", {"spaces": spaces})


@login_required
def space_create(request):
    _staff_or_403(request)
    if not _is_admin(request):
        raise PermissionDenied
    if request.method == "POST":
        name = (request.POST.get("name") or "").strip()
        if not name:
            messages.error(request, "A space needs a name.")
            return redirect("wiki:space_create")
        space, created = Space.objects.get_or_create(
            organization=request.organization, name=name[:120]
        )
        if not created:
            messages.error(request, f"“{space.name}” already exists.")
            return redirect("wiki:space_detail", slug=space.slug)
        messages.success(request, f"Space “{space.name}” created.")
        return redirect("wiki:space_detail", slug=space.slug)
    return render(
        request,
        "wiki/space_form.html",
        {"space": None, "submit_label": "Create Space", "colours": SPACE_COLOURS},
    )


@login_required
def space_edit(request, slug):
    _staff_or_403(request)
    if not _is_admin(request):
        raise PermissionDenied
    space = get_object_or_404(_spaces(request), slug=slug)
    if request.method == "POST":
        name = (request.POST.get("name") or "").strip()
        if not name:
            messages.error(request, "A space needs a name.")
            return redirect("wiki:space_edit", slug=space.slug)
        if _spaces(request).exclude(pk=space.pk).filter(name=name[:120]).exists():
            messages.error(request, f"“{name[:120]}” already exists.")
            return redirect("wiki:space_edit", slug=space.slug)
        space.name = name[:120]
        space.description = (request.POST.get("description") or "").strip()[:300]
        space.icon_color = (request.POST.get("icon_color") or "lavender").strip()[:20]
        space.save()
        messages.success(request, f"Space “{space.name}” updated.")
        return redirect("wiki:space_detail", slug=space.slug)
    return render(
        request,
        "wiki/space_form.html",
        {"space": space, "submit_label": "Save Changes", "colours": SPACE_COLOURS},
    )


@login_required
def space_detail(request, slug):
    _staff_or_403(request)
    space = get_object_or_404(_spaces(request), slug=slug)
    ctx = {
        "space": space,
        "tree": _tree(space),
        "can_manage_spaces": _is_admin(request),
    }
    return render(request, "wiki/space_detail.html", ctx)


@login_required
def page_detail(request, slug):
    _staff_or_403(request)
    page = get_object_or_404(_pages(request).select_related("space", "updated_by"), slug=slug)
    Page.objects.filter(pk=page.pk).update(views=F("views") + 1)

    nodes = page_tree(page.space)
    previous, following = neighbours(page, nodes)
    ancestors = page.ancestors()
    words = len(page.body.split())
    ctx = {
        "page": page,
        "space": page.space,
        "ancestors": ancestors,
        "section": ancestors[0] if ancestors else None,
        "nodes": nodes,
        "previous": previous,
        "next": following,
        "read_minutes": max(1, round(words / 200)),
        "other_spaces": _spaces(request).exclude(pk=page.space_id),
        "html": render_markdown(page.body, user=request.user, organization=request.organization),
        "children": page.children.all().order_by("order", "title", "pk"),
        "attachments": page.attachments.all(),
        "can_delete": _is_admin(request),
        "tree": _tree(page.space, current=page),
        "backlinks": backlinks_for(page),
    }
    return render(request, "wiki/page_detail.html", ctx)


def _read_post_title(request, errors):
    title = (request.POST.get("title") or "").strip()
    if not title:
        errors["title"] = "A page needs a title."
        return title
    if len(title) > 200:
        errors["title"] = "Titles are limited to 200 characters."
    return title


def _read_post_body(request, errors):
    body = request.POST.get("body") or ""
    if len(body) > MAX_BODY:
        errors["body"] = f"Bodies are limited to {MAX_BODY:,} characters."
    return body


def _read_post_space(request, errors):
    space_slug = (request.POST.get("space") or "").strip()
    space = _spaces(request).filter(slug=space_slug).first()
    if space is None:
        errors["space"] = "Pick the space this page lives in."
    return space


def _read_post_parent(request, errors):
    parent_slug = (request.POST.get("parent") or "").strip()
    if not parent_slug:
        return None
    parent = _pages(request).filter(slug=parent_slug).first()
    if parent is None:
        errors["parent"] = "That parent page does not exist."
    return parent


def _read_post_owner(request, errors):
    owner_id = (request.POST.get("owner") or "").strip()
    if not owner_id:
        return None
    owner = _people(request).filter(pk=owner_id).first() if owner_id.isdigit() else None
    if owner is None:
        errors["owner"] = "Pick someone on the team, or nobody."
    return owner


def _add_page_clean_errors(page, errors):
    """Add the model's own complaints, keeping the ones already found."""
    try:
        page.clean()
    except ValidationError as exc:
        for field, messages_ in exc.error_dict.items():
            errors.setdefault(str(field), str(messages_[0]))


def _read_post(request, page):
    """Apply the posted editor to ``page``'s fields and report what refused.

    Validation is ``Page.clean()`` plus the two length limits the model's
    fields cannot express for a textarea; the return is field name → message.
    The error dict keeps its insertion order, so the first message is always
    the first thing that was wrong with the post.

    A rejected save leaves ``page`` holding the attempted values — which is
    what an editor should redraw — but never touches the stored row.
    """
    errors: dict[str, str] = {}
    title = _read_post_title(request, errors)
    body = _read_post_body(request, errors)
    space = _read_post_space(request, errors)
    parent = _read_post_parent(request, errors)
    owner = _read_post_owner(request, errors)

    page.title = title[:200]
    page.body = body
    page.owner = owner
    if space is not None:
        page.space = space
    page.parent = parent

    _add_page_clean_errors(page, errors)
    return errors


def _editor_context(request, page, *, errors, submit_label, is_new):
    # A new page has no space yet when the posted one does not exist.
    space = page.space if page.space_id else None
    return {
        "page": page,
        "space": space,
        "spaces": _spaces(request),
        "parents": _parents_of(space, page),
        "people": _people(request),
        "templates": PageTemplate.objects.all(),
        "errors": errors,
        "submit_label": submit_label,
        "is_new": is_new,
        "preview_html": ""
        if is_new
        else render_markdown(page.body, user=request.user, organization=request.organization),
    }


@login_required
def page_new(request):
    _staff_or_403(request)
    if not _spaces(request).exists():
        # A page lives in a space, and a new organization has none.
        messages.info(request, "Add a space first. Pages live in spaces.")
        return redirect("wiki:space_create" if _is_admin(request) else "wiki:home")
    if request.method == "POST":
        page = Page(author=request.user)
        errors = _read_post(request, page)
        if errors:
            return render(
                request,
                "wiki/page_form.html",
                _editor_context(
                    request, page, errors=errors, submit_label="Create Page", is_new=True
                ),
            )
        page.is_published_to_help_center = request.POST.get("is_published") == "on"
        page.updated_by = request.user
        page.save()
        save_version(page, request.user, summary=(request.POST.get("summary") or "").strip())
        save_page_links(page, request.user)
        messages.success(request, f"Page “{page.title}” created.")
        return redirect(page.get_absolute_url())

    space = _spaces(request).filter(slug=request.GET.get("space", "")).first()
    if space is None:
        space = _spaces(request).first()
    parent_slug = request.GET.get("parent", "")
    parent = None
    if space is not None and parent_slug:
        parent = _pages(request).filter(space=space, slug=parent_slug).first()

    template_id = request.GET.get("template", "")
    template_pk = int(template_id) if template_id.isdigit() else None
    body = ""
    if template_pk is not None:
        body = (
            PageTemplate.objects.filter(pk=template_pk).values_list("body", flat=True).first() or ""
        )

    page = Page(
        title=(request.GET.get("title") or "")[:200],
        body=body,
        space=space,
        parent=parent,
        owner=request.user,
    )
    ctx = _editor_context(request, page, errors={}, submit_label="Create Page", is_new=True)
    ctx["selected_template"] = template_pk
    return render(request, "wiki/page_form.html", ctx)


@login_required
def page_edit(request, slug):
    _staff_or_403(request)
    page = get_object_or_404(_pages(request), slug=slug)
    if request.method == "POST":
        was_parent = page.parent_id
        was_space = page.space_id
        errors = _read_post(request, page)
        if errors:
            return render(
                request,
                "wiki/page_form.html",
                _editor_context(
                    request, page, errors=errors, submit_label="Save Changes", is_new=False
                ),
            )
        page.updated_by = request.user
        page.is_published_to_help_center = request.POST.get("is_published") == "on"
        with transaction.atomic():
            page.save()
            if page.space_id != was_space:
                # The branch moves with its page; leaving it behind orphans it.
                move_branch(page, was_space)
        summary = (request.POST.get("summary") or "").strip()
        if page.parent_id != was_parent and not summary:
            summary = "Moved"
        save_version(page, request.user, summary=summary)
        save_page_links(page, request.user)
        messages.success(request, f"Page “{page.title}” saved.")
        return redirect(page.get_absolute_url())

    return render(
        request,
        "wiki/page_form.html",
        _editor_context(request, page, errors={}, submit_label="Save Changes", is_new=False),
    )


@login_required
def page_history(request, slug):
    _staff_or_403(request)
    page = get_object_or_404(_pages(request), slug=slug)
    return render(
        request,
        "wiki/page_history.html",
        {"page": page, "versions": page.versions.select_related("author").all()},
    )


@login_required
def page_version(request, slug, number):
    _staff_or_403(request)
    page = get_object_or_404(_pages(request), slug=slug)
    version = get_object_or_404(page.versions.select_related("author"), number=number)
    return render(
        request,
        "wiki/page_version.html",
        {
            "page": page,
            "version": version,
            "html": render_markdown(
                version.body, user=request.user, organization=request.organization
            ),
        },
    )


def _diff_lines(old_body: str, new_body: str) -> list[tuple[str, str]]:
    """``unified_diff`` output as (class, line) pairs for the template."""
    rows: list[tuple[str, str]] = []
    for line in difflib.unified_diff(old_body.splitlines(), new_body.splitlines(), lineterm=""):
        if line.startswith("+++") or line.startswith("---"):
            rows.append(("ctx", escape(line)))
        elif line.startswith("+"):
            rows.append(("add", escape(line)))
        elif line.startswith("-"):
            rows.append(("del", escape(line)))
        else:
            rows.append(("ctx", escape(line)))
    return rows


@login_required
def page_diff(request, slug):
    _staff_or_403(request)
    page = get_object_or_404(_pages(request), slug=slug)

    def wanted(name):
        raw = request.GET.get(name, "")
        return int(raw) if raw.isdigit() else None

    b = wanted("b")
    if b is None:
        latest = page.versions.order_by("-number").first()
        b = 0 if latest is None else latest.number
    a = wanted("a")
    if a is None:
        a = b - 1

    old = page.versions.filter(number=a).first()
    new = page.versions.filter(number=b).first()
    if old is None or new is None:
        raise Http404("No such version.")

    return render(
        request,
        "wiki/page_diff.html",
        {"page": page, "old": old, "new": new, "lines": _diff_lines(old.body, new.body)},
    )


@login_required
def page_restore(request, slug, number):
    _staff_or_403(request)
    page = get_object_or_404(_pages(request), slug=slug)
    version = get_object_or_404(page.versions, number=number)
    if request.method == "POST":
        page.title = version.title
        page.body = version.body
        page.updated_by = request.user
        page.save()
        save_version(page, request.user, summary=f"Restored version {version.number}")
        save_page_links(page, request.user)
        messages.success(request, f"Version {version.number} restored.")
    return redirect(page.get_absolute_url())


@login_required
def page_move(request, slug):
    _staff_or_403(request)
    page = get_object_or_404(_pages(request).select_related("space"), slug=slug)
    if request.method != "POST":
        return redirect(page.get_absolute_url())

    parent_slug = (request.POST.get("parent") or "").strip()
    parent = None
    if parent_slug:
        parent = _pages(request).filter(space=page.space, slug=parent_slug).first()
        if parent is None:
            messages.error(request, "That parent page is not in this space.")
            return redirect(page.get_absolute_url())

    page.parent = parent
    try:
        page.clean()
    except ValidationError as exc:
        messages.error(request, str(exc.messages[0]))
        return redirect(page.get_absolute_url())

    order = (request.POST.get("order") or "").strip()
    if order.isdigit():
        page.order = int(order)
    page.updated_by = request.user
    page.save()
    messages.success(
        request,
        f"“{page.title}” moved to the top level."
        if parent is None
        else f"“{page.title}” moved under “{parent.title}”.",
    )
    return redirect(page.get_absolute_url())


@login_required
def page_delete(request, slug):
    _staff_or_403(request)
    if not _is_admin(request):
        raise PermissionDenied
    page = get_object_or_404(_pages(request).select_related("space"), slug=slug)
    if request.method == "POST":
        space_slug = page.space.slug
        title = page.title
        page.delete()
        messages.success(request, f"Page “{title}” deleted.")
        return redirect("wiki:space_detail", slug=space_slug)
    return render(
        request,
        "wiki/page_confirm_delete.html",
        {"page": page, "descendant_count": len(page.descendant_ids())},
    )


@login_required
def template_list(request):
    _templates_admin_or_403(request)
    return render(
        request,
        "wiki/template_list.html",
        {"templates_listed": PageTemplate.objects.all()},
    )


@login_required
def template_create(request):
    _templates_admin_or_403(request)
    if request.method == "POST":
        template = PageTemplate()
        errors = _read_template_post(request, template)
        if errors:
            return render(
                request,
                "wiki/template_form.html",
                {"editing": template, "errors": errors, "submit_label": "Create Template"},
            )
        template.save()
        messages.success(request, f"Template “{template.name}” created.")
        return redirect("wiki:template_list")
    return render(
        request,
        "wiki/template_form.html",
        {"editing": PageTemplate(), "errors": {}, "submit_label": "Create Template"},
    )


@login_required
def template_edit(request, pk):
    _templates_admin_or_403(request)
    template = get_object_or_404(PageTemplate, pk=pk)
    if request.method == "POST":
        errors = _read_template_post(request, template)
        if errors:
            return render(
                request,
                "wiki/template_form.html",
                {"editing": template, "errors": errors, "submit_label": "Save Changes"},
            )
        template.save()
        messages.success(request, f"Template “{template.name}” saved.")
        return redirect("wiki:template_list")
    return render(
        request,
        "wiki/template_form.html",
        {"editing": template, "errors": {}, "submit_label": "Save Changes"},
    )


@login_required
def template_delete(request, pk):
    _templates_admin_or_403(request)
    template = get_object_or_404(PageTemplate, pk=pk)
    if template.is_builtin:
        # A built-in is editable but never deletable: the wiki offers it because
        # it is useful to everyone, not because one admin kept it.
        messages.error(request, f"“{template.name}” is a built-in template and can't be deleted.")
        return redirect("wiki:template_list")
    if request.method == "POST":
        name = template.name
        template.delete()
        messages.success(request, f"Template “{name}” deleted.")
        return redirect("wiki:template_list")
    return render(request, "wiki/template_confirm_delete.html", {"editing": template})


def _templates_admin_or_403(request):
    """Page templates shape every page anyone starts; that is an admin's call."""
    _staff_or_403(request)
    if not _is_admin(request):
        raise PermissionDenied


def _read_template_post(request, template) -> dict[str, str]:
    """Apply the posted template form and report what refused."""
    errors: dict[str, str] = {}
    name = (request.POST.get("name") or "").strip()
    body = request.POST.get("body") or ""

    if not name:
        errors["name"] = "A template needs a name."
    elif len(name) > 120:
        errors["name"] = "Template names are limited to 120 characters."
    elif PageTemplate.objects.exclude(pk=template.pk).filter(name=name).exists():
        errors["name"] = "There is already a template with that name."
    if not body.strip():
        errors["body"] = "A template needs a body — it is what a new page starts as."
    elif len(body) > MAX_BODY:
        errors["body"] = f"Bodies are limited to {MAX_BODY:,} characters."

    if errors:
        return errors
    template.name = name
    template.description = (request.POST.get("description") or "").strip()[:200]
    template.body = body
    return {}


@login_required
def preview(request):
    """The editor's live preview, through the renderer the saved page uses."""
    _staff_or_403(request)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    try:
        payload = json.loads(request.body.decode("utf-8") or "")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({"error": "Send JSON with a body to preview."}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"error": "Send JSON with a body to preview."}, status=400)

    body = payload.get("body", "")
    if not isinstance(body, str):
        return JsonResponse({"error": "The body must be text."}, status=400)
    if len(body) > MAX_BODY:
        return JsonResponse({"error": "That page is too long to preview."}, status=413)

    return JsonResponse(
        {"html": render_markdown(body, user=request.user, organization=request.organization)}
    )


@login_required
def page_attach(request, slug):
    """Attach uploaded files to a page and hand back their Markdown."""
    _staff_or_403(request)
    if request.method != "POST":
        return HttpResponseBadRequest("POST required")
    page = get_object_or_404(_pages(request).select_related("space"), slug=slug)

    # Nothing is saved unless every file fits: half an upload is worse than none.
    limit = _max_attachment_size()
    files = [f for f in request.FILES.getlist("files") if f]
    for f in files:
        if f.size and f.size > limit:
            return JsonResponse({"error": f"{f.name} is too large"}, status=400)

    created = [
        PageAttachment.objects.create(
            page=page,
            file=f,
            original_name=f.name[:255],
            # Stored from the bytes, not the browser's claim (see apps/wiki/files.py).
            content_type=sniff_image(f) or "application/octet-stream",
            size=f.size or 0,
            uploaded_by=request.user,
        )
        for f in files
    ]
    return JsonResponse({"files": [_attachment_json(a) for a in created]})


def _may_open(request, attachment):
    """Staff open every file of their organization's wiki. Everybody else only one
    that a published guide shows them: a customer in their organization, a
    visitor in a public help center."""
    page = attachment.page
    own = request.organization is not None and page.space.organization == request.organization
    if own and getattr(request.user, "role", None) in ("agent", "admin"):
        return True
    # Attached but not in the text is not published.
    if not page.is_published_to_help_center or f"/attachment/{attachment.pk}/" not in page.body:
        return False
    from apps.portals.public import shown_to_visitors

    return own or shown_to_visitors(page)


@by_link
def attachment_download(request, pk):
    """The file itself: images inline so previews can point at them here."""
    attachment = get_object_or_404(PageAttachment.objects.select_related("page__space"), pk=pk)
    if not _may_open(request, attachment):
        if SESSION_KEY not in request.session:
            return redirect_to_login(request.get_full_path())
        raise Http404("No such file.")
    try:
        handle = attachment.file.open("rb")
    except FileNotFoundError as exc:
        raise Http404 from exc
    # Decided again from the bytes at serve time, so a row stored before this
    # check existed, or edited in the admin, cannot be served inline as HTML.
    image_type = sniff_image(handle)
    response = FileResponse(
        handle,
        as_attachment=image_type is None,
        filename=attachment.original_name,
        content_type=image_type or "application/octet-stream",
    )
    for header, value in SAFE_HEADERS.items():
        response[header] = value
    return response


def _attachment_json(attachment):
    url = reverse("wiki:attachment_download", args=[attachment.pk])
    name = attachment.original_name
    if attachment.content_type in INLINE_IMAGE_TYPES.values():
        # Alt text becomes an HTML attribute, so it is escaped before Markdown is.
        markdown = f"![{escape(name)}]({url})"
    else:
        markdown = f"[{name}]({url})"
    return {"name": name, "url": url, "markdown": markdown}
