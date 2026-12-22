"""CSV exports are SQSY Business, every CSV is formula-safe, CSAT cards need Business (#69)."""

from decimal import Decimal
from unittest import mock

from rest_framework.test import APIClient

from apps.projects import service as projects_service
from apps.reports.compute import compute, validate_report
from apps.reports.csvsafe import safe_cell
from apps.reports.test_compute import ReportTestCase, make_user


def business(on: bool):
    return mock.patch("apps.licensing.service.has_feature", return_value=on)


class SafeCellTests(ReportTestCase):
    def test_formula_text_is_neutralised(self):
        for text in ('=HYPERLINK("http://x")', "+1", "-cmd", "@SUM(A1)", "\tx", "\rx"):
            with self.subTest(text=text):
                self.assertEqual(safe_cell(text), "'" + text)

    def test_numbers_stay_numbers(self):
        self.assertEqual(safe_cell(-5), -5)
        self.assertEqual(safe_cell(-1.5), -1.5)
        self.assertEqual(safe_cell(Decimal("-2.50")), Decimal("-2.50"))
        self.assertEqual(safe_cell(None), "")
        self.assertEqual(safe_cell("plain"), "plain")


class CsvGateTests(ReportTestCase):
    def setUp(self):
        super().setUp()
        self.admin = make_user("boss", "admin")
        self.report_row = self.report([{"kind": "agent_load"}], owner=self.agent)
        self.api = APIClient()
        self.api.force_login(self.agent)

    def test_report_csv_needs_business(self):
        with business(False):
            resp = self.api.get(f"/reports/api/{self.report_row.id}/data/0.csv")
        self.assertEqual(resp.status_code, 402)

    def test_project_cost_csv_needs_business(self):
        project = projects_service.create_project(self.admin, "NET", "Networking", "scrum")
        self.client.force_login(self.admin)
        with business(False):
            resp = self.client.get(f"/projects/{project.key}/reports/cost.csv?by=epic")
        self.assertEqual(resp.status_code, 402)

    def test_ticket_export_still_needs_business(self):
        self.client.force_login(self.agent)
        with business(False):
            resp = self.client.get("/tickets/export.csv")
        self.assertEqual(resp.status_code, 402)

    def test_report_csv_neutralises_formulas_in_names(self):
        self.agent.first_name = '=HYPERLINK("http://evil.example")'
        self.agent.last_name = ""
        self.agent.save()
        with business(True):
            resp = self.api.get(f"/reports/api/{self.report_row.id}/data/0.csv")
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("'=HYPERLINK", body)
        self.assertNotIn("\n=HYPERLINK", body)
        self.assertNotIn('\n"=HYPERLINK', body)


class CsatCardTests(ReportTestCase):
    def test_csat_card_is_unavailable_in_community(self):
        api = APIClient()
        api.force_login(self.agent)
        with business(False):
            body = api.get("/reports/api/widgets/").json()
        self.assertFalse(body["widgets"]["csat"]["available"])
        with business(True):
            body = api.get("/reports/api/widgets/").json()
        self.assertTrue(body["widgets"]["csat"]["available"])

    def test_a_saved_csat_card_shows_a_business_notice_in_community(self):
        report = self.report([{"kind": "csat"}], owner=self.agent)
        with business(False):
            result = compute(report, 0, self.agent)
        self.assertEqual(result["shape"], "stat")
        self.assertEqual(result["data"]["label"], "Part of SQSY Business")

    def test_adding_a_csat_card_is_refused_in_community(self):
        payload = {
            "name": "Weekly",
            "description": "",
            "shared": False,
            "range_days": 30,
            "widgets": [{"kind": "csat"}],
            "departments": [],
            "projects": [],
            "saved_views": [],
        }
        with business(False):
            errors = validate_report(payload, self.agent, self.agent.organization)
        self.assertTrue(any("SQSY Business" in e for e in errors), errors)
