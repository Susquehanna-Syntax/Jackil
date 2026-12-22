"""The CRM on dashboards and reports: the sums, and who sees them."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from apps.dashboards.data import widget_data
from apps.dashboards.widgets import WIDGET_REGISTRY
from apps.reports.compute import compute, csv_for, validate_report
from apps.reports.models import Report
from apps.reports.widgets import REPORT_WIDGETS
from apps.tenancy.models import OrganizationMembership
from apps.tickets.models import Ticket

from .deals import move
from .invoices import create, credit, issue, pay
from .models import Deal, Stage
from .test_contracts import service
from .test_invoices import InvoiceCase, row

WIDGETS = [kind for kind, spec in WIDGET_REGISTRY.items() if spec["group"] == "crm"]
CARDS = [kind for kind, spec in REPORT_WIDGETS.items() if spec["group"] == "crm"]


def noon(day):
    return timezone.make_aware(datetime.combine(day, time(12)))


class FigureCase(InvoiceCase):
    def setUp(self):
        super().setUp()
        day = patch("apps.crm.figures.timezone.localdate", return_value=date(2026, 3, 20))
        day.start()
        self.addCleanup(day.stop)

    def widget(self, kind, user=None):
        return widget_data(f"crm_{kind}", {}, user or self.admin_a, self.org_a)["data"]

    def report(self, *kinds, owner=None, organization=None, **data):
        return Report.objects.create(
            name="Money",
            owner=owner or self.admin_a,
            organization=organization or self.org_a,
            widgets=[{"kind": kind} for kind in kinds],
            **data,
        )

    def card(self, kind, user=None, days=90, **card):
        report = self.report(f"crm_{kind}", range_days=days)
        report.widgets[0].update(card)
        return compute(report, 0, user or self.admin_a, today=date(2026, 3, 20))["data"]

    def series(self, *args, **kwargs):
        data = self.card(*args, **kwargs)
        return data["labels"], {row["name"]: row["values"] for row in data["series"]}

    def bill(self, amount, org=None, on=None, paid=None):
        """An invoice of *on*, and what was paid of it that day."""
        on = on or date(2026, 3, 10)
        invoice = issue(create(org or self.org_b, [row(amount)], self.admin_a))
        due = on + timedelta(days=30)
        type(invoice).objects.filter(pk=invoice.pk).update(issue_date=on, due_date=due)
        if paid:
            pay(invoice, Decimal(paid), date=on)
        invoice.refresh_from_db()
        return invoice

    def deal(self, kind="open", one_time=0, monthly=0, org=None, **data):
        first = Stage.objects.filter(kind="open").first()
        deal = Deal.objects.create(
            organization=org or self.org_b,
            title="x",
            stage=first,
            amount_one_time=one_time,
            amount_monthly=monthly,
            **data,
        )
        if kind != "open":
            move(deal, Stage.objects.filter(kind=kind).first(), self.admin_a, "Price")
        return deal

    def closed_on(self, deal, day):
        when = timezone.make_aware(timezone.datetime(day.year, day.month, day.day, 12))
        Deal.objects.filter(pk=deal.pk).update(closed_at=when)


class WidgetTests(FigureCase):
    def test_every_widget_works_with_nothing_to_show(self):
        for kind in WIDGETS:
            with self.subTest(kind):
                answer = widget_data(kind, {}, self.admin_a, self.org_a)
                self.assertEqual(answer["shape"], WIDGET_REGISTRY[kind]["shape"])
        self.assertIsNone(self.widget("win_rate")["value"])

    def test_pipeline_in_full_and_weighted(self):
        Stage.objects.filter(kind="open").update(probability=25)
        self.deal(one_time=1000, monthly=100)
        self.deal(one_time=500)
        self.deal("won", one_time=9000)
        self.deal(one_time=9000, org=self.gamma)
        self.assertEqual(
            self.widget("pipeline")["rows"],
            [["One-time", "$1,500.00", "$375.00"], ["Monthly", "$100.00", "$25.00"]],
        )

    def test_win_rate_looks_back_90_days(self):
        self.closed_on(self.deal("won"), date(2026, 3, 1))
        self.closed_on(self.deal("won"), date(2025, 12, 21))
        self.closed_on(self.deal("lost"), date(2026, 3, 20))
        self.closed_on(self.deal("lost"), date(2025, 12, 20))  # a day too long ago
        self.deal()
        data = self.widget("win_rate")
        self.assertEqual((data["value"], data["sub"]), (66.7, "2 won, 1 lost"))

    def test_recurring_revenue_counts_running_contracts(self):
        self.contract(service(), monthly_fee=Decimal(500))
        self.contract(kind="fixed", monthly_fee=Decimal(200), start=date(2026, 4, 1))
        self.contract(kind="fixed", monthly_fee=Decimal(200), active=False)
        self.contract(kind="fixed", monthly_fee=Decimal(200), organization=self.gamma)
        data = self.widget("mrr")
        self.assertEqual((data["value"], data["sub"]), (533, "1 running contract"))

    def test_received_is_money_and_not_credit(self):
        self.bill("100", paid="80")
        self.bill("100", on=date(2026, 2, 28), paid="100")
        self.bill("100", org=self.gamma, paid="100")
        issue(credit(self.bill("40"), self.admin_a))
        data = self.widget("received")
        self.assertEqual((data["value"], data["sub"]), (80, "1 payment"))

    def test_overdue(self):
        self.assertEqual(self.widget("overdue")["tone"], "ok")
        self.bill("100", on=date(2026, 2, 1), paid="30")
        self.bill("100")  # not due yet
        data = self.widget("overdue")
        self.assertEqual((data["value"], data["sub"], data["tone"]), (70, "1 invoice", "bad"))

    def test_top_clients_are_the_readers_own(self):
        self.bill("100", paid="100")
        self.bill("900", org=self.gamma, paid="900")
        self.assertEqual(self.widget("top_clients")["rows"], [["Beta", "$100.00"]])
        OrganizationMembership.objects.create(user=self.boss, organization=self.gamma)
        rows = self.widget("top_clients", self.boss)["rows"]
        self.assertEqual([amount for _, amount in rows], ["$900.00", "$100.00"])

    def test_utilization_counts_our_own_work_as_logged(self):
        self.time(date(2026, 3, 2), 3)
        self.time(date(2026, 3, 3), 1, org=self.org_a, billable=False)
        self.time(date(2026, 2, 3), 5)
        self.time(date(2026, 3, 3), 5, org=self.gamma)
        self.assertEqual(self.widget("utilization")["rows"], [["ann", 4.0, 3.0, "75%"]])


class CardTests(FigureCase):
    def test_every_card_works_with_nothing_to_show_in_every_chart(self):
        for kind in CARDS:
            for chart in REPORT_WIDGETS[kind]["charts"]:
                with self.subTest(kind=kind, chart=chart):
                    self.card(kind.removeprefix("crm_"), chart=chart)

    def test_revenue_by_month(self):
        self.bill("100", on=date(2025, 12, 5), paid="100")
        self.bill("200", on=date(2026, 2, 5))
        issue(credit(self.bill("50", on=date(2026, 2, 5)), self.admin_a))
        type(self.bill("1")).objects.filter(credit_of__isnull=False).update(
            issue_date=date(2026, 2, 6)
        )
        labels, values = self.series("revenue_by_month")
        # The report starts on 21 December; that month is counted in full.
        self.assertEqual(labels, ["2025-12", "2026-01", "2026-02", "2026-03"])
        self.assertEqual(values["Invoiced"], [100, None, 200, 1])
        self.assertEqual(values["Received"], [100, None, None, None])

    def test_revenue_by_client_as_a_table_and_csv(self):
        self.bill("100", paid="99.5")
        self.bill("900", org=self.gamma, paid="900")
        self.assertEqual(self.card("revenue_by_client", chart="table")["rows"], [["Beta", "99.50"]])
        report = self.report("crm_revenue_by_client", range_days=90)
        csv = csv_for(report, 0, self.admin_a, today=date(2026, 3, 20))
        self.assertEqual(csv, "Client,Received\nBeta,99.5\n")

    def test_tickets_by_client(self):
        def ticket(organization, created, closed=None):
            row = Ticket.objects.create(title="T", description="D", organization=organization)
            times = {"created_at": noon(created), "closed_at": closed and noon(closed)}
            status = "resolved" if closed else "open"
            Ticket.objects.filter(pk=row.pk).update(status=status, **times)

        long_ago, inside = date(2025, 6, 1), date(2026, 3, 2)
        ticket(self.org_b, inside, closed=inside)
        ticket(self.org_b, inside)
        ticket(self.org_b, long_ago, closed=inside)
        ticket(self.org_b, long_ago, closed=long_ago)
        ticket(self.org_a, inside)  # our own
        ticket(self.gamma, inside)  # a client the reader does not work for
        labels, values = self.series("tickets_by_client")
        self.assertEqual(labels, ["Beta"])
        self.assertEqual(values, {"Created": [2], "Resolved": [2], "Open now": [1]})

    def test_deals_by_source(self):
        for kind, source in (("won", "referral"), ("won", "referral"), ("lost", "website")):
            self.closed_on(self.deal(kind, source=source), date(2026, 3, 1))
        self.deal(source="partner")
        labels, values = self.series("deals_by_source")
        self.assertEqual(labels, ["Referral", "Website"])
        self.assertEqual(values, {"Won": [2, 0], "Lost": [0, 1]})

    def test_contract_hours(self):
        contract = self.contract()
        self.time(date(2026, 3, 2), 2.5)
        labels, values = self.series("contract_hours")
        self.assertEqual(labels, [f"Beta ({contract.number})"])
        self.assertEqual(values, {"Used": [2.5], "Agreed": [10]})

    def test_owed_by_age(self):
        self.bill("100", on=date(2026, 2, 1), paid="30")  # due 3 March
        self.bill("20")
        rows = self.card("aging")["rows"]
        self.assertEqual(rows, [["Beta", "20.00", "70.00", "0.00", "0.00", "0.00"]])


class ReaderTests(FigureCase):
    """Who gets the numbers."""

    def setUp(self):
        super().setUp()
        self.bill("100", paid="100")

    def hidden(self, user, organization):
        for kind in WIDGETS:
            answer = widget_data(kind, {}, user, organization)
            self.assertEqual((answer["shape"], answer["data"]["value"]), ("stat", 0), kind)
        report = self.report(*CARDS, organization=organization, shared=True)
        for index, kind in enumerate(CARDS):
            answer = compute(report, index, user)
            self.assertEqual((answer["shape"], answer["data"]["value"]), ("stat", 0), kind)
        errors = validate_report(
            {"name": "x", "range_days": 30, "widgets": [{"kind": CARDS[0]}]}, user, organization
        )
        self.assertEqual(errors, ["Card 1: CRM cards are for people who work with the CRM."])

    def test_a_clients_own_staff_see_nothing(self):
        self.hidden(self.admin_b, self.org_b)

    def test_nothing_on_a_clients_dashboards_and_reports(self):
        # Its own staff read those too, and its inbox sends them.
        self.hidden(self.admin_a, self.org_b)

    def test_nothing_without_the_feature(self):
        with patch("apps.licensing.service.has_feature", return_value=False):
            self.hidden(self.admin_a, self.org_a)
            self.assertEqual(self.offered(), (set(), set()))

    def test_nothing_for_an_api_key(self):
        self.admin_a.key_organization_id = self.org_a.pk
        self.hidden(self.admin_a, self.org_a)

    def offered(self):
        widgets = self.client.get(reverse("dashboards:dashboard-catalog")).json()["widgets"]
        cards = self.client.get(reverse("reports:api_widgets")).json()["widgets"]
        return (
            {kind for kind in widgets if kind in WIDGETS},
            {kind for kind in CARDS if cards[kind]["available"]},
        )

    def test_the_catalogs_offer_them_to_consultants(self):
        self.assertEqual(self.offered(), (set(WIDGETS), set(CARDS)))
        self.client.force_login(self.admin_b)
        self.assertEqual(self.offered(), (set(), set()))

    def test_a_shared_report_shows_each_reader_their_own_companies(self):
        report = self.report("crm_revenue_by_client", shared=True, range_days=90)
        cole = self.person("cole", "agent", self.org_a)
        today = date(2026, 3, 20)
        self.assertEqual(compute(report, 0, self.agent, today)["data"]["labels"], ["Beta"])
        self.assertEqual(compute(report, 0, cole, today)["data"]["labels"], [])

    def test_vigil_is_not_offered_them(self):
        from apps.vigil.api import _offerable

        self.assertFalse(any(_offerable(kind) for kind in WIDGETS))
