"""Tests for the staff time report and its CSV export (issue #47)."""

import csv
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Department, User
from apps.tenancy.models import Organization, OrganizationMembership
from apps.tickets.models import Ticket
from apps.timetracking import reports
from apps.timetracking.models import BillingRate, TimeEntry

START = date(2026, 6, 1)
END = date(2026, 6, 30)


def business_on():
    """Patch the one function ``feature_enabled`` asks for a Business slug."""
    patcher = patch("apps.licensing.service.has_feature", side_effect=lambda slug: True)
    patcher.start()
    return patcher


class ReportFixture(TestCase):
    """Two orgs, two departments, three agents and six time entries.

    Five entries sit in June 2026 (e1..e5), one in May (e6, out of range).
    Amounts: e1 50.00, e2 25.00, e3 0.00 (not billable), e4 60.00,
    e5 0.00 (agent with no billing rate).
    """

    def setUp(self):
        self.it = Department.objects.create(name="IT Support")
        self.facilities = Department.objects.create(name="Facilities")
        self.org = Organization.objects.create(name="Acme", slug="acme", ticket_key_prefix="ACM")
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.ana = User.objects.create_user(username="ana", password="pass", role="agent")
        self.ben = User.objects.create_user(username="ben", password="pass", role="agent")
        self.cal = User.objects.create_user(username="cal", password="pass", role="agent")
        # Ana and Ben also work for Acme; Cal only in the default organization.
        for agent in (self.ana, self.ben):
            OrganizationMembership.objects.create(user=agent, organization=self.org)
        BillingRate.objects.create(
            user=self.ana, hourly_rate=Decimal("50.00"), effective_from=date(2026, 1, 1)
        )
        BillingRate.objects.create(
            user=self.ben, hourly_rate=Decimal("40.00"), effective_from=date(2026, 1, 1)
        )
        self.t1 = Ticket.objects.create(
            title="Printer down", description="D", created_by=self.customer, department=self.it
        )
        self.t2 = Ticket.objects.create(
            title="Desk wobble",
            description="D",
            created_by=self.customer,
            department=self.facilities,
            organization=self.org,
        )
        self.t3 = Ticket.objects.create(title="No dept", description="D", created_by=self.customer)
        self.entries = [
            TimeEntry.objects.create(
                ticket=self.t1, user=self.ana, entry_date=date(2026, 6, 2), minutes=60
            ),
            TimeEntry.objects.create(
                ticket=self.t2, user=self.ana, entry_date=date(2026, 6, 3), minutes=30
            ),
            TimeEntry.objects.create(
                ticket=self.t1,
                user=self.ana,
                entry_date=date(2026, 6, 4),
                minutes=30,
                billable=False,
                note="hold for vendor",
            ),
            TimeEntry.objects.create(
                ticket=self.t2, user=self.ben, entry_date=date(2026, 6, 2), minutes=90
            ),
            TimeEntry.objects.create(
                ticket=self.t3, user=self.cal, entry_date=date(2026, 6, 5), minutes=15
            ),
            TimeEntry.objects.create(
                ticket=self.t1, user=self.ana, entry_date=date(2026, 5, 28), minutes=60
            ),
        ]


class TotalsTests(ReportFixture):
    def test_totals_by_agent(self):
        self.assertEqual(
            reports.totals(START, END, "agent", Organization.objects.all()),
            [
                {"group": "ana", "minutes": 120, "amount": Decimal("75.00")},
                {"group": "ben", "minutes": 90, "amount": Decimal("60.00")},
                {"group": "cal", "minutes": 15, "amount": Decimal("0.00")},
            ],
        )

    def test_totals_by_department(self):
        self.assertEqual(
            reports.totals(START, END, "department", Organization.objects.all()),
            [
                {"group": "Facilities", "minutes": 120, "amount": Decimal("85.00")},
                {"group": "IT Support", "minutes": 90, "amount": Decimal("50.00")},
                # No department sorts last, not first (SQL NULL order varies).
                {"group": None, "minutes": 15, "amount": Decimal("0.00")},
            ],
        )

    def test_totals_by_billable(self):
        self.assertEqual(
            reports.totals(START, END, "billable", Organization.objects.all()),
            [
                {"group": False, "minutes": 30, "amount": Decimal("0.00")},
                {"group": True, "minutes": 195, "amount": Decimal("135.00")},
            ],
        )

    def test_totals_by_organization(self):
        self.assertEqual(
            reports.totals(START, END, "organization", Organization.objects.all()),
            [
                {"group": "Acme", "minutes": 120, "amount": Decimal("85.00")},
                {"group": "Default", "minutes": 105, "amount": Decimal("50.00")},
            ],
        )


class TotalsAmountAgreementTests(ReportFixture):
    """The page total must equal the sum of the per-entry amounts the CSV
    and ticket views show, even where a row lands exactly on a half cent."""

    def test_totals_amount_matches_entry_amount_on_half_cent(self):
        # 93 minutes at $12.10/hour is exactly $18.755 per entry.
        entry = TimeEntry.objects.create(
            ticket=self.t1,
            user=self.ben,
            entry_date=date(2026, 6, 10),
            minutes=93,
            hourly_rate=Decimal("12.10"),
        )
        ben = next(
            row
            for row in reports.totals(START, END, "agent", Organization.objects.all())
            if row["group"] == "ben"
        )
        self.assertEqual(ben["amount"], Decimal("60.00") + entry.amount)

    def test_totals_amount_matches_entry_amount_negative_rate(self):
        entry = TimeEntry.objects.create(
            ticket=self.t1,
            user=self.ben,
            entry_date=date(2026, 6, 10),
            minutes=93,
            hourly_rate=Decimal("-12.10"),
        )
        ben = next(
            row
            for row in reports.totals(START, END, "agent", Organization.objects.all())
            if row["group"] == "ben"
        )
        self.assertEqual(ben["amount"], Decimal("60.00") + entry.amount)


class ReportCsvTests(ReportFixture):
    def test_csv_refused_when_csv_export_off(self):
        self.addCleanup(patch.stopall)
        self.client.force_login(self.ana)
        # The report page itself is not Business-gated.
        self.assertEqual(self.client.get(reverse("timetracking:report")).status_code, 200)
        self.assertEqual(self.client.get(reverse("timetracking:report-csv")).status_code, 402)

        business_on()
        on = self.client.get(reverse("timetracking:report-csv"))
        self.assertEqual(on.status_code, 200)
        self.assertEqual(on["Content-Type"], "text/csv")

    def test_csv_columns_and_amount_format(self):
        self.addCleanup(patch.stopall)
        business_on()
        self.client.force_login(self.ana)
        response = self.client.get(
            reverse("timetracking:report-csv"), {"start": "2026-06-01", "end": "2026-06-30"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv")
        rows = list(csv.reader(response.content.decode().splitlines()))
        self.assertEqual(
            rows[0],
            [
                "entry_date",
                "ticket_id",
                "ticket_title",
                "user",
                "department",
                "minutes",
                "billable",
                "hourly_rate",
                "amount",
                "note",
            ],
        )
        # Only the five June entries; the May entry stays out.
        self.assertEqual(len(rows), 6)
        by_day_and_user = {(row[0], row[3]): row for row in rows[1:]}
        self.assertEqual(
            by_day_and_user[("2026-06-02", "ana")],
            [
                "2026-06-02",
                str(self.t1.pk),
                "Printer down",
                "ana",
                "IT Support",
                "60",
                "true",
                "50.00",
                "50.00",
                "",
            ],
        )
        self.assertEqual(
            by_day_and_user[("2026-06-04", "ana")],
            [
                "2026-06-04",
                str(self.t1.pk),
                "Printer down",
                "ana",
                "IT Support",
                "30",
                "false",
                "50.00",
                "0.00",
                "hold for vendor",
            ],
        )
        # No billing rate: fixed-point 0.00, not a bare zero.
        self.assertEqual(
            by_day_and_user[("2026-06-05", "cal")],
            ["2026-06-05", str(self.t3.pk), "No dept", "cal", "", "15", "true", "", "0.00", ""],
        )


class ReportAccessTests(ReportFixture):
    def test_report_is_staff_only(self):
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse("timetracking:report")).status_code, 403)
        self.assertEqual(self.client.get(reverse("timetracking:report-csv")).status_code, 403)
        self.client.logout()
        anon = self.client.get(reverse("timetracking:report"))
        self.assertEqual(anon.status_code, 302)
        self.assertIn("/accounts/login/", anon.url)
        self.client.force_login(self.ana)
        page = self.client.get(
            reverse("timetracking:report"),
            {"start": "2026-06-01", "end": "2026-06-30", "group": "agent"},
        )
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "ana")
        self.assertContains(page, "ben")


class TicketTimeCardTests(ReportFixture):
    def test_the_card_lists_entries_and_offers_delete_only_where_allowed(self):
        self.client.force_login(self.ana)
        self.client.post(reverse("tenancy:switch_org"), {"org_id": self.org.pk})
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.t2.pk]))
        mine, bens = self.entries[1], self.entries[3]
        self.assertContains(page, "90 min")
        self.assertContains(page, reverse("timetracking:ticket-time-delete", args=[mine.pk]))
        self.assertNotContains(page, reverse("timetracking:ticket-time-delete", args=[bens.pk]))

    def test_a_former_agent_cannot_delete_their_old_entries(self):
        self.ana.role = "customer"
        self.ana.save()
        self.client.force_login(self.ana)
        url = reverse("timetracking:ticket-time-delete", args=[self.entries[0].pk])
        self.assertEqual(self.client.post(url).status_code, 403)
        self.assertTrue(TimeEntry.objects.filter(pk=self.entries[0].pk).exists())

    def test_a_running_timer_is_not_in_the_report(self):
        self.client.force_login(self.cal)
        before = reports.entries_between(START, END, Organization.objects.all()).count()
        TimeEntry.objects.create(
            ticket=self.t1, user=self.cal, entry_date=END, minutes=0, started_at=timezone.now()
        )
        self.assertEqual(
            reports.entries_between(START, END, Organization.objects.all()).count(), before
        )

    def test_formulas_in_a_note_are_disarmed(self):
        self.addCleanup(patch.stopall)
        business_on()
        self.entries[0].note = "=HYPERLINK(1)"
        self.entries[0].save()
        self.client.force_login(self.ana)
        body = self.client.get(
            reverse("timetracking:report-csv"), {"start": "2026-06-01", "end": "2026-06-30"}
        ).content.decode()
        self.assertIn(",'=HYPERLINK(1)", body)
