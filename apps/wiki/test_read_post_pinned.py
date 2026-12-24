from django.test import RequestFactory, TestCase

from apps.accounts.models import User
from apps.wiki.models import Page, Space
from apps.wiki.views import MAX_BODY, _read_post


class ReadPostPinnedTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.agent = User.objects.create_user(
            "read-post-agent", "read-post-agent@x.com", "pw", role="agent"
        )
        self.organization = self.agent.organization
        self.space = Space.objects.create(name="Read post", organization=self.organization)
        self.other_space = Space.objects.create(
            name="Read post other", organization=self.organization
        )

    def data(self, **changes):
        values = {
            "title": "Runbook",
            "body": "steps",
            "space": self.space.slug,
            "parent": "",
            "owner": "",
        }
        values.update(changes)
        return values

    def read(self, data, page=None):
        request = self.factory.post("/wiki/new/", data)
        request.user = self.agent
        request.organization = self.organization
        page = page or Page(space=self.space, title="Original", body="original")
        return _read_post(request, page), page

    def test_field_errors_keep_exact_text_and_insertion_order(self):
        errors, page = self.read(
            self.data(
                title=" ",
                body="x" * (MAX_BODY + 1),
                space="missing-space",
                parent="missing-parent",
                owner="not-a-number",
            )
        )
        self.assertEqual(
            errors,
            {
                "title": "A page needs a title.",
                "body": "Bodies are limited to 1,000,000 characters.",
                "space": "Pick the space this page lives in.",
                "parent": "That parent page does not exist.",
                "owner": "Pick someone on the team, or nobody.",
            },
        )
        self.assertEqual(list(errors), ["title", "body", "space", "parent", "owner"])
        self.assertEqual(page.title, "")
        self.assertEqual(page.body, "x" * (MAX_BODY + 1))

    def test_title_limit_still_truncates_the_attempted_value_only(self):
        page = Page.objects.create(space=self.space, title="Original", body="original")
        errors, attempted = self.read(self.data(title="x" * 201), page=page)
        self.assertEqual(errors, {"title": "Titles are limited to 200 characters."})
        self.assertEqual(attempted.title, "x" * 200)
        page.refresh_from_db()
        self.assertEqual(page.title, "Original")

    def test_owner_errors_cover_non_numeric_and_missing_people(self):
        for owner in ("not-a-number", "999999"):
            with self.subTest(owner=owner):
                errors, _ = self.read(self.data(owner=owner))
                self.assertEqual(errors, {"owner": "Pick someone on the team, or nobody."})

    def test_model_errors_follow_post_errors_and_keep_their_text(self):
        foreign = Page.objects.create(space=self.other_space, title="Foreign")
        errors, _ = self.read(self.data(parent=foreign.slug, owner="999999"))
        self.assertEqual(list(errors), ["owner", "parent"])
        self.assertEqual(errors["owner"], "Pick someone on the team, or nobody.")
        self.assertEqual(errors["parent"], "['The parent page must be in the same space.']")

        page = Page.objects.create(space=self.space, title="Self")
        errors, _ = self.read(self.data(parent=page.slug), page=page)
        self.assertEqual(errors, {"parent": "['A page cannot be its own parent.']"})

        root = Page.objects.create(space=self.space, title="Root")
        child = Page.objects.create(space=self.space, title="Child", parent=root)
        errors, _ = self.read(self.data(parent=child.slug), page=root)
        self.assertEqual(errors, {"parent": "['A page cannot be one of its own descendants.']"})

    def test_valid_post_applies_attempted_values_without_saving(self):
        root = Page.objects.create(space=self.space, title="Root")
        page = Page.objects.create(space=self.space, title="Original", body="original")
        errors, attempted = self.read(
            self.data(title="New title", body="new body", parent=root.slug, owner=self.agent.pk),
            page=page,
        )
        self.assertEqual(errors, {})
        self.assertEqual(attempted.title, "New title")
        self.assertEqual(attempted.body, "new body")
        self.assertEqual(attempted.parent, root)
        self.assertEqual(attempted.owner, self.agent)
        page.refresh_from_db()
        self.assertEqual(page.title, "Original")
        self.assertEqual(page.body, "original")
        self.assertIsNone(page.parent)
