from django.test import SimpleTestCase

from apps.dashboards.contract import validate_payload


class CheckSeriesPinnedTests(SimpleTestCase):
    def valid(self):
        return {
            "kind": "line",
            "labels": ["Mon", "Tue"],
            "series": [{"name": "Tickets", "values": [1, 2]}],
        }

    def test_series_errors_keep_exact_text_and_precedence(self):
        cases = [
            ({}, "series: 'kind' is required"),
            ({"kind": "pie"}, "series: kind 'pie' is not one of bar/line/area/stacked-bar"),
            ({"kind": "line"}, "series: 'labels' is required"),
            (
                {"kind": "line", "labels": "Mon"},
                "series: 'labels' must be a list of strings",
            ),
            (
                {"kind": "line", "labels": ["Mon", 1]},
                "series: 'labels' must be a list of strings",
            ),
            ({"kind": "line", "labels": []}, "series: 'series' is required"),
            (
                {"kind": "line", "labels": [], "series": {}},
                "series: 'series' must be a list",
            ),
            (
                {"kind": "line", "labels": [], "series": [None]},
                "series: series 0 must be an object",
            ),
            (
                {"kind": "line", "labels": [], "series": [{}]},
                "series: series 0: 'name' is required",
            ),
            (
                {
                    "kind": "line",
                    "labels": [],
                    "series": [{"name": 1, "values": []}],
                },
                "series: series 0: 'name' must be a string, got int",
            ),
            (
                {"kind": "line", "labels": [], "series": [{"name": "S"}]},
                "series: series 0: 'values' is required",
            ),
            (
                {
                    "kind": "line",
                    "labels": [],
                    "series": [{"name": "S", "values": "1"}],
                },
                "series: series 0: 'values' must be a list of numbers",
            ),
            (
                {
                    "kind": "line",
                    "labels": [],
                    "series": [{"name": "S", "values": [True]}],
                },
                "series: series 0: 'values' must be a list of numbers",
            ),
            (
                {
                    "kind": "line",
                    "labels": ["Mon", "Tue"],
                    "series": [{"name": "S", "values": [1]}],
                },
                "series: series 0: 1 values for 2 labels",
            ),
            (
                {
                    "kind": "line",
                    "labels": [],
                    "series": [{"name": "S", "values": [], "extra": 1}],
                },
                "series: series 0: unknown key 'extra'",
            ),
            (
                {**self.valid(), "extra": 1},
                "series: unknown key 'extra'",
            ),
        ]
        for data, message in cases:
            with self.subTest(message=message):
                with self.assertRaises(ValueError) as ctx:
                    validate_payload("series", data)
                self.assertEqual(str(ctx.exception), message)

    def test_valid_series_and_missing_points_still_pass(self):
        validate_payload("series", self.valid())
        data = self.valid()
        data["series"][0]["values"] = [None, 2]
        validate_payload("series", data)
