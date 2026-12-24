"""The sales pipeline: moving deals, the board and the forecast."""

from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier, Thread

from django.db import connection
from django.test import TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.tenancy.models import Organization

from .deals import forecast, move, start
from .models import Activity, CompanyProfile, Deal, DealEvent, Pipeline, Stage
from .templatetags.crm_tags import money
from .tests import CrmCase
from .timeline import Timeline


class DealCase(CrmCase):
    def setUp(self):
        super().setUp()
        self.stages = {stage.name: stage for stage in Stage.objects.all()}

    def deal(self, title="New server", stage="Lead", **data):
        data = {"organization": self.org_b, "owner": self.admin_a} | data
        deal = Deal(title=title, stage=self.stages[stage], **data)
        start(deal, self.admin_a)
        return deal

    def drop(self, deal, stage, **data):
        body = {"stage": self.stages[stage].pk} | data
        url = reverse("crm:deal_move", args=[deal.pk])
        return self.client.post(url, body, content_type="application/json")


class MoveTests(DealCase):
    def test_every_move_is_kept_and_closing_has_a_date(self):
        deal = self.deal()
        for stage, closed in (("Proposal", False), ("Won", True), ("Lead", False)):
            with self.subTest(stage=stage):
                answer = self.drop(deal, stage)
                self.assertEqual(answer.json(), {"stage": self.stages[stage].pk})
                deal.refresh_from_db()
                self.assertEqual((deal.stage.name, bool(deal.closed_at)), (stage, closed))
        moves = list(DealEvent.objects.values_list("from_stage", "to_stage", "actor"))
        who = self.admin_a.pk
        expected = [("Won", "Lead", who), ("Proposal", "Won", who), ("Lead", "Proposal", who)]
        self.assertEqual(moves, [*expected, ("", "Lead", who)])
        # Dropped where it was: nothing happened.
        self.drop(deal, "Lead")
        self.assertEqual(DealEvent.objects.count(), 4)

    def test_a_lost_deal_needs_a_reason_until_it_is_open_again(self):
        deal = self.deal()
        for reason in ({}, {"lost_reason": "  "}):
            refused = self.drop(deal, "Lost", **reason)
            self.assertContains(refused, "Say why", status_code=400)
        page = self.client.get(
            reverse("crm:deal_move", args=[deal.pk]), {"stage": self.stages["Lost"].pk}
        )
        self.assertContains(page, "selected>Lost")
        data = {"stage": self.stages["Lost"].pk, "lost_reason": "Too dear"}
        self.assertEqual(self.post("deal_move", deal.pk, data=data).status_code, 302)
        deal.refresh_from_db()
        self.assertEqual((deal.lost_reason, bool(deal.closed_at)), ("Too dear", True))
        self.post("deal_move", deal.pk, data=data | {"lost_reason": "Went elsewhere"})
        deal.refresh_from_db()
        self.assertEqual((deal.lost_reason, DealEvent.objects.count()), ("Went elsewhere", 2))
        self.drop(deal, "Qualified", lost_reason="left over")
        deal.refresh_from_db()
        self.assertEqual((deal.lost_reason, deal.closed_at), ("", None))

    def test_what_is_not_a_move_is_refused(self):
        deal = self.deal()
        other = Pipeline.objects.create(name="Projects")
        self.stages["Elsewhere"] = Stage.objects.create(pipeline=other, name="Elsewhere")
        self.assertEqual(self.drop(deal, "Elsewhere").status_code, 400)
        url = reverse("crm:deal_move", args=[deal.pk])
        for body in ("[]", "{", '{"stage": "x"}', '{"stage": [1]}', "{}"):
            with self.subTest(body=body):
                answer = self.client.post(url, body, content_type="application/json")
                self.assertEqual(answer.status_code, 400)
                self.assertTrue(answer.json()["error"])
        self.assertEqual(DealEvent.objects.count(), 1)

    def test_winning_makes_the_company_a_client(self):
        company = CompanyProfile.objects.create(organization=self.org_b, status="prospect")
        bystander = CompanyProfile.objects.create(organization=self.gamma, status="lead")
        deal = self.deal()
        for stage, status in (("Lost", "prospect"), ("Won", "client"), ("Lead", "client")):
            self.drop(deal, stage, lost_reason="x")
            company.refresh_from_db()
            self.assertEqual(company.status, status)
        bystander.refresh_from_db()
        self.assertEqual(bystander.status, "lead")


class RaceTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_moves_at_once_follow_each_other(self):
        pipeline = Pipeline.objects.create(name="Race")
        one, two, three = (
            Stage.objects.create(pipeline=pipeline, name=name, order=n)
            for n, name in enumerate(("One", "Two", "Three"))
        )
        user = User.objects.create_user("racer", role="admin")
        deal = Deal(organization=Organization.default(), title="Race", stage=one)
        start(deal, user)
        together = Barrier(2)

        def run(stage):
            together.wait()
            move(deal, stage, user)
            connection.close()

        threads = [Thread(target=run, args=(stage,)) for stage in (two, three)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        first, second = DealEvent.objects.exclude(from_stage="").order_by("pk")
        self.assertEqual(first.from_stage, "One")
        self.assertEqual(second.from_stage, first.to_stage)


class PageTests(DealCase):
    def test_a_new_deal_from_a_company_and_from_the_board(self):
        data = {
            "title": "Backup",
            "stage": self.stages["Qualified"].pk,
            "amount_one_time": "1200.50",
            "amount_monthly": "99",
            "source": "referral",
        }
        person = self.contact()
        mine = data | {"owner": self.agent.pk, "contact": person.pk}
        self.post("company_deal_create", "beta", data=mine)
        deal = Deal.objects.get()
        self.assertEqual(
            (deal.organization, deal.contact, deal.owner, deal.created_by),
            (self.org_b, person, self.agent, self.admin_a),
        )
        page = self.get("deal_detail", deal.pk)
        self.assertContains(page, "$1,200.50 + $99.00 a month")
        self.assertContains(page, "Qualified")
        self.post("deal_create", data=data | {"organization": self.org_b.pk})
        self.assertEqual(Deal.objects.latest("pk").owner, self.admin_a)
        self.assertEqual(DealEvent.objects.count(), 2)
        for wrong in (
            {"organization": self.gamma.pk},
            {"organization": self.org_a.pk},
            {"stage": self.stages["Won"].pk},
            {"amount_monthly": "-1"},
        ):
            with self.subTest(wrong=wrong):
                page = self.post("deal_create", data=data | {"organization": self.org_b.pk} | wrong)
                self.assertContains(page, "field-error")

    def test_editing_leaves_the_stage_alone(self):
        deal = self.deal()
        data = {"title": "Bigger server", "amount_one_time": 5, "amount_monthly": 0}
        data |= {"source": "other", "stage": self.stages["Won"].pk}
        self.assertEqual(self.post("deal_edit", deal.pk, data=data).status_code, 302)
        deal.refresh_from_db()
        self.assertEqual((deal.title, deal.stage.name), ("Bigger server", "Lead"))

    def test_the_board(self):
        mine = self.deal("Mine", amount_one_time=100)
        hers = self.deal("Hers", owner=self.agent, amount_one_time=50, amount_monthly=9)
        self.deal("Hidden", organization=self.gamma, amount_one_time=1000)
        old, fresh = self.deal("Old"), self.deal("Fresh")
        for deal in (old, fresh):
            self.drop(deal, "Won")
        Deal.objects.filter(pk=old.pk).update(closed_at=timezone.now() - timedelta(days=31))
        page = self.get("pipeline")
        lead, *_, won, lost = page.context["stages"]
        self.assertEqual((lead.cards, won.cards, lost.cards), ([mine, hers], [fresh], []))
        self.assertEqual((lead.one_time, lead.monthly), (150, 9))
        self.assertNotContains(page, "Hidden")
        only = self.get("pipeline", owner=self.agent.pk, pipeline="x").context["stages"][0]
        self.assertEqual(only.cards, [hers])
        empty = Pipeline.objects.create(name="Empty")
        self.assertEqual(self.get("pipeline", pipeline=empty.pk).context["stages"], [])

    def test_a_follow_up_about_a_deal(self):
        deal, other = self.deal(), self.deal("Not here", organization=self.gamma)
        form = reverse("crm:follow_up_create", args=["beta"])
        self.assertContains(self.client.get(form, {"deal": deal.pk}), f'value="{deal.pk}" selected')
        self.assertNotContains(self.client.get(form, {"deal": other.pk}), "Not here")
        data = {"subject": "Ring", "due_at": "2027-01-01T10:00", "deal": deal.pk}
        data["owner"] = self.admin_a.pk
        added = self.post("follow_up_create", "beta", data=data)
        self.assertRedirects(added, reverse("crm:deal_detail", args=[deal.pk]))
        self.assertContains(self.get("deal_detail", deal.pk), "Ring")

    def test_who_deletes_one(self):
        deal = self.deal()
        Activity.objects.create(
            organization=self.org_b, kind="note", subject="Kept", done_at=timezone.now(), deal=deal
        )
        self.client.force_login(self.agent)
        self.assertEqual(self.post("deal_delete", deal.pk, data={}).status_code, 403)
        self.client.force_login(self.admin_a)
        self.assertEqual(self.post("deal_delete", deal.pk, data={}).status_code, 302)
        self.assertFalse(Deal.objects.exists())
        self.assertIsNone(Activity.objects.get().deal)

    def test_the_timeline_has_its_moves(self):
        self.drop(self.deal(), "Won")
        self.assertEqual([e["kind"] for e in Timeline(self.org_b)[:9]], ["deal", "deal"])
        self.assertContains(self.get("company_topic", "beta", "history"), "Lead → Won")


class ForecastTests(DealCase):
    def test_amounts_times_their_chance_by_month(self):
        today = date(2026, 11, 15)
        for stage, one_time, monthly, close in (
            ("Lead", "100.05", "0", date(2026, 11, 15)),  # 10%
            ("Proposal", "200", "10.01", date(2026, 11, 30)),  # 50%
            ("Negotiation", "1000", "0", date(2027, 4, 30)),  # 75%, the sixth month
            ("Lead", "10", "0", date(2027, 5, 1)),
            ("Lead", "20", "0", date(2026, 11, 14)),
            ("Lead", "30", "0", None),
            ("Won", "9999", "9999", date(2026, 11, 20)),
        ):
            self.deal(
                stage=stage,
                amount_one_time=Decimal(one_time),
                amount_monthly=Decimal(monthly),
                expected_close=close,
            )
        rows, total = forecast(Deal.objects.all(), today)
        shown = [
            (row.get("month") or row["label"], row["deals"], row["one_time"], row["monthly"])
            for row in rows
            if row["deals"]
        ]
        self.assertEqual(
            shown,
            [
                (date(2026, 11, 1), 2, Decimal("110.01"), Decimal("5.01")),
                (date(2027, 4, 1), 1, Decimal("750.00"), Decimal("0.00")),
                ("Should have closed by now", 1, Decimal("2.00"), Decimal("0.00")),
                ("Later", 1, Decimal("1.00"), Decimal("0.00")),
                ("No date", 1, Decimal("3.00"), Decimal("0.00")),
            ],
        )
        self.assertEqual(len([row for row in rows if "month" in row]), 6)
        self.assertEqual(
            (total["deals"], total["one_time"], total["monthly"]),
            (6, Decimal("866.01"), Decimal("5.01")),
        )

    def test_the_page_has_only_my_companies(self):
        self.deal(organization=self.gamma, amount_one_time=1000)
        self.assertEqual(self.get("forecast").context["total"]["deals"], 0)
        self.deal(amount_one_time=1000)
        self.assertContains(self.get("forecast"), "$100.00")

    def test_money_in_other_currencies(self):
        for code, shown in (("USD", "$1,234.50"), ("GBP", "£1,234.50"), ("CHF", "CHF 1,234.50")):
            with override_settings(CRM_CURRENCY=code):
                self.assertEqual(money(Decimal("1234.5")), shown)
