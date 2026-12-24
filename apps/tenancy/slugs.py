from django.utils.text import slugify


def free_slug(row, text, fallback, field="slug"):
    """A slug of *text* that no other row of the model has: "vpn", "vpn-2", ..."""
    model = type(row)
    base = slugify(text)[: model._meta.get_field(field).max_length - 8] or fallback
    others = model.objects.exclude(pk=row.pk)
    slug, n = base, 1
    while others.filter(**{field: slug}).exists():
        n += 1
        slug = f"{base}-{n}"
    return slug
