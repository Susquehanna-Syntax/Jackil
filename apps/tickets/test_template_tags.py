"""The ``user_display`` tag: names a person, or says their account is gone."""

from django.template import Context, Template
from django.test import SimpleTestCase


class FakePerson:
    def __init__(self, full_name="", username="ada"):
        self._full_name = full_name
        self.username = username

    def get_full_name(self):
        return self._full_name


class UserDisplayTagTests(SimpleTestCase):
    def render(self, context):
        tpl = Template("{% load tickets_tags %}<{% user_display person %}>")
        return tpl.render(Context(context))

    def test_prefers_the_full_name(self):
        self.assertEqual(self.render({"person": FakePerson("Ada Lovelace")}), "<Ada Lovelace>")

    def test_falls_back_to_the_username_without_a_full_name(self):
        self.assertEqual(self.render({"person": FakePerson("", "ada2")}), "<ada2>")

    def test_missing_account_shows_the_placeholder(self):
        self.assertEqual(self.render({"person": None}), "<Deleted user>")
