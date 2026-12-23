"""PickMany: a form field picked in the shared window (static/js/jackil-pick.js)."""

from django import forms
from django.test import TestCase

from apps.accounts.models import User
from apps.ui.forms import PickMany


class PickManyTests(TestCase):
    def test_it_is_a_select_the_window_can_use_and_reads_several(self):
        people = [User.objects.create_user(name, f"{name}@x.com", "pw") for name in ("ann", "bob")]

        class Form(forms.Form):
            who = forms.ModelMultipleChoiceField(
                User.objects.all(), widget=PickMany(none="Nobody yet"), required=False
            )

        html = str(Form(initial={"who": people[:1]})["who"])
        self.assertIn("data-pick", html)
        self.assertIn('data-none="Nobody yet"', html)
        self.assertEqual(html.count("selected"), 1)
        form = Form({"who": [person.pk for person in people]})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertCountEqual(form.cleaned_data["who"], people)
