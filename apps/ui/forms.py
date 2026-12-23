"""Form fields drawn by the app's own scripts."""

from django import forms


class PickMany(forms.SelectMultiple):
    """Pick any number from a searchable window (static/js/jackil-pick.js).

    What is chosen can be a person: they get a face and a second line."""

    def __init__(self, attrs=None, *, none="Choose", **kwargs):
        super().__init__({"data-pick": "", "data-none": none, **(attrs or {})}, **kwargs)

    def create_option(self, name, value, *args, **kwargs):
        option = super().create_option(name, value, *args, **kwargs)
        person = getattr(value, "instance", None)
        if hasattr(person, "avatar_color"):
            option["attrs"]["data-color"] = person.avatar_color or "lavender"
            option["attrs"]["data-note"] = " · ".join(
                filter(None, [person.department, person.email])
            )
        return option
