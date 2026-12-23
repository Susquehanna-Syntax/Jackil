import uuid

from django.test import TestCase
from rest_framework.reverse import reverse
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.dashboards.models import Dashboard


class LayoutUpdatePinnedTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            "layout-owner", "layout-owner@x.com", "pw", role="agent"
        )
        self.other = User.objects.create_user(
            "layout-other", "layout-other@x.com", "pw", role="agent"
        )
        self.board = Dashboard.objects.create(owner=self.user, name="Layout")
        self.client.force_login(self.user)

    def put(self, widgets, board=None):
        board = board or self.board
        return self.client.put(
            reverse("dashboards:dashboard-layout", [board.id]),
            {"widgets": widgets},
            format="json",
        )

    def assert_layout_error(self, widgets, message, status=400):
        response = self.put(widgets)
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.json(), {"error": message})

    def test_layout_errors_keep_their_exact_text_and_precedence(self):
        cases = [
            (None, "widgets must be a list"),
            ({}, "widgets must be a list"),
            (["not an object"], "each widget must be an object"),
            (
                [{"kind": "not_a_widget", "x": "bad", "w": 1, "h": 1}],
                "unknown widget kind: 'not_a_widget'",
            ),
            (
                [{"kind": "ticket_list", "x": "bad", "w": 1, "h": 1}],
                "x and y must be integers",
            ),
            (
                [{"kind": "ticket_list", "x": -1, "y": 0}],
                "x and y must be non-negative",
            ),
            (
                [{"kind": "ticket_list", "x": 0, "y": 0}],
                "each widget must carry w and h; a widget with no size cannot be placed",
            ),
            (
                [{"kind": "ticket_list", "x": 0, "y": 0, "w": "bad", "h": 2}],
                "w and h must be integers",
            ),
        ]
        for widgets, message in cases:
            with self.subTest(message=message):
                self.assert_layout_error(widgets, message)

    def test_layout_visibility_and_ownership_errors_are_unchanged(self):
        self.client.force_login(self.other)
        response = self.put([], board=self.board)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"error": "not found"})

        response = self.client.put(
            reverse("dashboards:dashboard-layout", [uuid.uuid4()]),
            {"widgets": []},
            format="json",
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"error": "not found"})

        self.board.shared = True
        self.board.save()
        response = self.put([], board=self.board)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"error": "only the owner may edit this dashboard"})
