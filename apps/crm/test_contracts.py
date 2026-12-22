"""Contracts: the hours used of them, when they start and end, and who is told."""

import io
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from apps.inbox.models import Inbox, OutboundEmail
from apps.notifications.models import Notification
from apps.timetracking.models import TimeEntry

from .answers import answer
from .contracts import activate, cancel, renewed, review, save, usage
from .models import CompanyProfile, ContactProfile, Contract, ContractLine
from .quotes import mark_sent
from .test_quotes import QuoteCase, line
from .timeline import Timeline


def service():
    return ContractLine(description="Backups", unit_price=Decimal(33))


class ContractCase(QuoteCase):
    def setUp(self):
        super().setUp()
        self.on(date(2026, 3, 20))

    def on(self, day):
        """Make it *day*."""
        for name in ("contracts", "models", "contract_views", "forms"):
            mock = patch(f"apps.crm.{name}.timezone.localdate", return_value=day)
            mock.start()
            self.addCleanup(mock.stop)

    def contract(self, *lines, active=True, **data):
        data = {
            "organization": self.org_b,
            "title": "Care",
            "start": date(2026, 1, 1),
            "included_hours": Decimal(10),
        } | data
        contract = save(Contract(**data), list(lines), self.admin_a)
        return activate(contract) if active else contract

    def block(self, **data):
        return self.contract(**{"kind": "block", "block_hours": Decimal(20)} | data)

    def time(self, day, hours, org=None, **data):
        return TimeEntry.objects.create(
            ticket=self.ticket(org or self.org_b),
            user=self.agent,
            entry_date=day,
            minutes=int(hours * 60),
            **data,
        )


class UsageTests(ContractCase):
    def test_only_billable_time_of_this_company_in_this_month_counts(self):
        contract = self.contract()
        self.time(date(2026, 3, 1), 2)
        self.time(date(2026, 3, 31), 1.5)
        self.time(date(2026, 3, 5), 4, billable=False)
        self.time(date(2026, 2, 28), 4)
        self.time(date(2026, 4, 1), 4)
        self.time(date(2026, 3, 5), 4, org=self.gamma)
        self.time(date(2026, 3, 5), 4, started_at=timezone.now())  # still running
        now = usage(contract)
        self.assertEqual((now.used, now.total, now.left, now.over), (210, 600, 390, 0))
        self.assertEqual((now.start, now.end), (date(2026, 3, 1), date(2026, 3, 31)))
        self.assertEqual(now.percent, 35)

    def test_time_before_the_first_and_after_the_last_day_does_not_count(self):
        contract = self.contract(start=date(2026, 3, 10), end=date(2026, 3, 20))
        for day in (9, 10, 20, 21):
            self.time(date(2026, 3, day), 1)
        self.assertEqual(usage(contract).used, 120)
        # Another day is answered with the nearest period.
        self.assertEqual(usage(contract, date(2025, 1, 1)).start, date(2026, 3, 10))
        self.assertEqual(usage(contract, date(2027, 1, 1)).end, date(2026, 3, 20))

    def test_hours_left_over_last_for_one_month(self):
        contract = self.contract(rollover_unused=True)
        self.time(date(2026, 2, 5), 14)
        expected = {
            1: (0, 0),  # 10 left
            2: (10, 14),  # those first, then 4 of its own: 6 left
            3: (6, 0),  # the 6 are gone, its own 10 are left
            4: (10, 0),
        }
        for month, (carried, used) in expected.items():
            with self.subTest(month=month):
                now = usage(contract, date(2026, month, 15))
                self.assertEqual((now.carried / 60, now.used / 60), (carried, used))
        self.time(date(2026, 3, 5), 17)
        self.assertEqual(usage(contract).over, 60)
        self.assertEqual(usage(contract, date(2026, 4, 15)).carried, 0)
        plain = Contract(kind="retainer", start=contract.start, included_hours=10)
        plain.organization = self.org_b
        self.assertEqual(usage(plain, date(2026, 2, 15)).over, 240)

    def test_a_block_counts_from_its_first_day_on(self):
        contract = self.block()
        for month in (1, 2, 3):
            self.time(date(2026, month, 5), 7)
        now = usage(contract, date(2026, 1, 5))
        self.assertEqual((now.used, now.over, now.percent), (21 * 60, 60, 105))

    def test_other_kinds_have_no_hours(self):
        self.assertIsNone(usage(self.contract(kind="fixed", monthly_fee=100)))

    def test_a_rounded_share_never_says_all_too_early(self):
        contract = self.contract()
        self.time(date(2026, 3, 1), 9.99)
        self.assertEqual(usage(contract).percent, 99)


class TermTests(SimpleTestCase):
    def test_a_renewal_ends_the_day_before_the_next_term(self):
        for end, months, expected in (
            (date(2026, 12, 31), 12, date(2027, 12, 31)),
            (date(2026, 1, 31), 1, date(2026, 2, 28)),
            (date(2026, 2, 28), 1, date(2026, 3, 31)),
            (date(2026, 11, 14), 3, date(2027, 2, 14)),
            (date(2028, 1, 30), 1, date(2028, 2, 28)),
        ):
            with self.subTest(end=end):
                self.assertEqual(renewed(Contract(end=end, renews_for=months)), expected)


class RunningTests(ContractCase):
    def test_numbers_and_starting(self):
        CompanyProfile.objects.create(organization=self.org_b, status="lead")
        first, second = self.contract(active=False), self.contract(active=False)
        self.assertEqual((first.number, second.number), ("C-0001", "C-0002"))
        first = activate(first)
        self.org_b.crm.refresh_from_db()
        self.assertEqual((first.status, self.org_b.crm.status), ("active", "client"))
        self.assertEqual(Timeline(self.org_b)[:1][0]["row"], first)
        with self.assertRaisesMessage(ValidationError, "active already"):
            activate(first)
        with self.assertRaisesMessage(ValidationError, "last day has passed"):
            activate(self.contract(active=False, end=date(2026, 3, 19)))

    def test_one_contract_with_hours_at_a_time(self):
        first = self.contract(end=date(2026, 6, 30))
        for other in ({}, {"start": date(2026, 6, 30)}, {"kind": "block"}):
            with self.assertRaisesMessage(ValidationError, "C-0001 covers"):
                self.contract(**other)
        self.contract(start=date(2026, 7, 1))
        self.contract(kind="fixed", monthly_fee=5)
        self.contract(organization=self.gamma)
        first.end = None
        with self.assertRaisesMessage(ValidationError, "covers"):
            save(first, [], self.admin_a)
        # One that renews has no last day yet.
        first.refresh_from_db()
        first.renews_for = 12
        with self.assertRaisesMessage(ValidationError, "covers"):
            save(first, [], self.admin_a)

    def test_cancelling_keeps_today_and_makes_room_after_it(self):
        cancel(self.contract(active=False))  # never ran, so it is in nobody's way
        first = cancel(self.contract())
        self.assertEqual((first.status, first.end), ("cancelled", date(2026, 3, 20)))
        with self.assertRaisesMessage(ValidationError, "until 20 Mar 2026"):
            self.contract(start=date(2026, 3, 20))
        self.contract(start=date(2026, 3, 21))
        with self.assertRaisesMessage(ValidationError, "cancelled already"):
            save(first, [], self.admin_a)

    def test_an_active_one_keeps_its_kind_and_first_day(self):
        contract = self.contract(service())
        contract.kind, contract.start, contract.title = "block", date(2026, 2, 1), "New"
        contract.status = "draft"
        save(contract, [], self.agent)
        contract.refresh_from_db()
        self.assertEqual((contract.kind, contract.start), ("retainer", date(2026, 1, 1)))
        self.assertEqual((contract.title, contract.status), ("New", "active"))
        self.assertEqual(contract.created_by, self.admin_a)

    def test_the_last_day_ends_it_or_renews_it(self):
        over = self.contract(end=date(2026, 3, 20))
        on = self.contract(kind="fixed", end=date(2026, 3, 20), renews_for=1)
        review()
        over.refresh_from_db()
        self.assertEqual(over.status, "active")
        self.on(date(2026, 6, 1))  # nobody looked for a while
        call_command("crm_reminders", stdout=io.StringIO())
        over.refresh_from_db()
        on.refresh_from_db()
        self.assertEqual((over.status, over.end), ("ended", date(2026, 3, 20)))
        self.assertEqual((on.status, on.end), ("active", date(2026, 6, 20)))


class AlertTests(ContractCase):
    def setUp(self):
        super().setUp()
        Inbox.objects.get_or_create(organization=self.org_a, active=True)
        CompanyProfile.objects.create(organization=self.org_b, account_owner=self.agent)
        self.other = self.person("other", "agent", self.org_b)

    def told(self):
        verbs = list(Notification.objects.values_list("recipient__username", "verb"))
        Notification.objects.all().delete()
        return verbs

    def test_each_threshold_is_told_once_a_month(self):
        self.contract()
        self.time(date(2026, 3, 2), 7)
        self.assertEqual((review(), self.told()), (0, []))
        self.time(date(2026, 3, 3), 2)  # past 75 and at 90
        review()
        told = self.told()
        people = {self.admin_a.username, self.admin_b.username, self.agent.username}
        self.assertEqual({name for name, _ in told}, people)
        self.assertTrue(all("90% of the hours of this month" in verb for _, verb in told), told)
        self.assertEqual(len(told), 3)
        self.assertIn("Used: 9 of 10 hours", OutboundEmail.objects.first().body)
        self.assertEqual((review(), self.told()), (0, []))
        self.time(date(2026, 3, 4), 2)
        self.assertEqual((review(), review()), (3, 0))
        self.on(date(2026, 4, 1))
        self.assertEqual(review(), 0)
        self.time(date(2026, 4, 1), 8)
        self.assertEqual(review(), 3)

    def test_a_block_tells_once_and_not_every_month(self):
        self.block()
        self.time(date(2026, 1, 2), 16)
        self.assertEqual(review(), 3)
        self.on(date(2026, 4, 2))
        self.assertEqual(review(), 0)

    def test_the_end_is_told_a_month_before_the_last_day_to_give_notice(self):
        contract = self.contract(end=date(2026, 6, 30), notice_days=60, renews_for=12)
        self.on(date(2026, 3, 31))
        self.assertEqual((review(), contract.is_expiring), (0, False))
        self.on(date(2026, 4, 1))
        self.assertEqual((review(), contract.is_expiring), (3, True))
        verb = self.told()[0][1]
        self.assertIn("renews after 30 Jun 2026, with notice until 01 May 2026", verb)
        self.assertEqual(review(), 0)

    def test_one_that_fails_does_not_stop_the_others(self):
        self.contract()
        self.contract(kind="fixed", end=date(2026, 4, 1))
        real = usage

        def broken(contract, on=None):
            if contract.kind == "retainer":
                raise RuntimeError
            return real(contract, on)

        with patch("apps.crm.contracts.usage", broken), self.assertLogs("jackil.crm", "ERROR"):
            self.assertEqual(review(), 3)

    def test_nothing_without_the_licence_or_before_the_start(self):
        self.contract(start=date(2026, 3, 21), end=date(2026, 3, 25))
        self.assertEqual(review(), 0)
        self.on(date(2026, 3, 21))
        with patch("apps.licensing.service.has_feature", return_value=False):
            self.assertEqual(review(), 0)
        self.assertEqual(review(), 3)


class PageTests(ContractCase):
    def body(self, *rows, **data):
        fields = {
            "title": "Care",
            "kind": "retainer",
            "start": "2026-01-01",
            "notice_days": 0,
            "billing_day": 1,
            "included_hours": "10",
        }
        return self.form(*rows) | fields | data

    def test_writing_and_changing_one(self):
        CompanyProfile.objects.create(organization=self.org_b, hourly_rate=95)
        page = self.get("contract_create", "beta")
        self.assertContains(page, 'value="95.00"')
        data = self.body({"description": "Backups"}, block_hours="99", hourly_rate="120")
        self.post("contract_create", "beta", data=data)
        contract = Contract.objects.get()
        self.assertEqual((contract.status, contract.block_hours), ("draft", 0))
        self.assertEqual((contract.hourly_rate, contract.lines.get().net), (120, 10))
        self.post("contract_activate", contract.pk, data={})
        data = self.body(title="Better care", kind="block", start="2025-01-01")
        self.post("contract_edit", contract.pk, data=data)
        contract.refresh_from_db()
        self.assertEqual((contract.title, contract.kind), ("Better care", "retainer"))
        self.assertEqual((contract.start, contract.lines.count()), (date(2026, 1, 1), 0))
        self.post("contract_cancel", contract.pk, data={})
        self.assertRedirects(
            self.get("contract_edit", contract.pk),
            reverse("crm:contract_detail", args=[contract.pk]),
        )

    def test_what_a_contract_needs(self):
        for change, field in (
            ({"included_hours": ""}, "included_hours"),
            ({"included_hours": "-5"}, "included_hours"),
            ({"hourly_rate": "x"}, "hourly_rate"),
            ({"kind": "block"}, "block_hours"),
            ({"kind": "block", "block_hours": "5", "renews_for": "1"}, "renews_for"),
            ({"kind": "fixed"}, "monthly_fee"),
            ({"kind": "recurring"}, "__all__"),
            ({"end": "2025-12-31"}, "end"),
            ({"renews_for": "12"}, "end"),
            ({"billing_day": "31"}, "billing_day"),
        ):
            with self.subTest(change=change):
                page = self.post("contract_create", "beta", data=self.body(**change))
                self.assertIn(field, page.context["form"].errors)
        self.assertFalse(Contract.objects.exists())
        # A mistake in something this kind does not use is in nobody's way.
        data = self.body(kind="fixed", monthly_fee="50", included_hours="x")
        self.assertEqual(self.post("contract_create", "beta", data=data).status_code, 302)

    def test_an_active_one_that_would_overlap_says_so_on_the_form(self):
        first = self.contract(end=date(2026, 6, 30))
        self.contract(start=date(2026, 7, 1))
        page = self.post("contract_edit", first.pk, data=self.body())
        self.assertContains(page, "C-0002 covers")

    def test_the_page_shows_a_month_and_its_time(self):
        contract = self.contract(rollover_unused=True)
        self.time(date(2026, 3, 2), 1, note="In March")
        self.time(date(2026, 2, 2), 1, note="In February")
        page = self.get("contract_detail", contract.pk)
        self.assertContains(page, "In March")
        self.assertNotContains(page, "In February")
        self.assertContains(page, "1 of 20 hours used")
        page = self.get("contract_detail", contract.pk, month="2026-02")
        self.assertContains(page, "In February")
        for odd in ("2030-01", "1999-01", "x", "2026-13", "0000-00"):
            page = self.get("contract_detail", contract.pk, month=odd)
            self.assertEqual(page.status_code, 200, odd)
        for name in ("contract_list", "contract_new"):
            self.assertEqual(self.get(name).status_code, 200)
        self.assertContains(self.get("contract_list"), "C-0001")
        self.assertContains(self.get("company_detail", "beta"), "C-0001")

    def test_from_an_accepted_quote(self):
        quote = mark_sent(self.quote(line("10", text="Once"), line("20", recurring=True)))
        url = reverse("crm:contract_create", args=["beta"])
        self.assertNotContains(self.client.get(f"{url}?quote={quote.pk}"), "New server")
        answer(quote, accepted=True, name="Cy")
        page = self.client.get(f"{url}?quote={quote.pk}")
        self.assertContains(page, "New server")
        self.assertNotContains(page, "Once</textarea>")
        rows = [form.initial["unit_price"] for form in page.context["lines"].forms]
        self.assertEqual(rows, [20])
        self.assertContains(self.get("quote_detail", quote.pk), f"?quote={quote.pk}")

    def test_the_client_sees_what_runs_if_they_deal_with_us(self):
        self.contract(service(), title="Shown")
        self.contract(title="Draft one", active=False)
        self.contract(title="Gamma's", organization=self.gamma)
        self.time(date(2026, 3, 2), 2.5)
        person = self.contact()
        self.client.force_login(person)
        url = reverse("quotes:billing")
        self.assertNotContains(self.client.get(url), "Shown")
        ContactProfile.objects.filter(user=person).update(primary=True)
        page = self.client.get(url)
        self.assertContains(page, "Shown")
        self.assertContains(page, "2.5 of 10 hours used")
        for hidden in ("Draft one", "Gamma"):
            self.assertNotContains(page, hidden)
        self.assertEqual(ContractLine.objects.count(), 1)
