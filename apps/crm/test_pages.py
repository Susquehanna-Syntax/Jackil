"""How the pages of the CRM hang together: today, the lists, a company's tabs and
the way from a deal to its invoice."""

from datetime import timedelta
from decimal import Decimal

from django.urls import reverse
from django.utils import timezone

from .chain import chain
from .models import (
    Activity,
    ContactProfile,
    Contract,
    Deal,
    Invoice,
    InvoiceLine,
    Quote,
    QuoteLine,
    Stage,
)
from .tests import CrmCase


class PageCase(CrmCase):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()

    def deal(self, title="New server", stage="Lead", **data):
        data = {"organization": self.org_b, "owner": self.admin_a} | data
        return Deal.objects.create(title=title, stage=Stage.objects.get(name=stage), **data)

    def quote(self, number="Q-1", **data):
        data = {"organization": self.org_b, "title": "The offer", "valid_until": self.today} | data
        return Quote.objects.create(number=number, **data)

    def contract(self, number="C-1", **data):
        data = {"organization": self.org_b, "title": "Care", "start": self.today} | data
        return Contract.objects.create(number=number, **data)

    def invoice(self, number="I-1", days=-1, **data):
        """One that was due *days* from today, and has one line of 100."""
        data = {"organization": self.org_b, "status": Invoice.SENT, "subtotal": 100} | data
        due = self.today + timedelta(days=days)
        return Invoice.objects.create(number=number, due_date=due, **data)


class TodayTests(PageCase):
    def test_it_has_what_waits_and_nothing_of_a_company_you_do_not_work_for(self):
        late = self.invoice(settled=40)
        self.invoice("I-2", days=1)
        self.invoice("I-3", status=Invoice.PAID)
        waiting = self.quote(status=Quote.SENT, sent_at=timezone.now())
        self.quote("Q-2", status=Quote.SENT, valid_until=self.today - timedelta(days=1))
        ending = self.contract(status=Contract.ACTIVE, end=self.today + timedelta(days=10))
        self.contract("C-2", status=Contract.ACTIVE, end=self.today + timedelta(days=200))
        noticed = {"end": self.today + timedelta(days=200), "notice_days": 190}
        soon = self.contract("C-3", status=Contract.ACTIVE, **noticed)
        hidden = {"organization": self.gamma}
        self.invoice("I-4", **hidden)
        self.quote("Q-3", status=Quote.SENT, **hidden)
        self.contract("C-4", status=Contract.ACTIVE, end=self.today, **hidden)
        shown = self.get("today").context
        self.assertEqual((shown["late"], shown["late_sum"]), ([late], Decimal(60)))
        self.assertEqual(list(shown["waiting"]), [waiting])
        self.assertEqual(shown["renewing"], [ending, soon])

    def test_a_follow_up_starts_with_its_company(self):
        self.assertEqual(
            list(self.get("follow_up_new").context["companies"].values_list("slug", flat=True)),
            ["beta"],
        )
        self.assertRedirects(
            self.get("follow_up_new", company="beta"),
            reverse("crm:follow_up_create", args=["beta"]),
        )
        self.assertEqual(self.get("follow_up_new", company="gamma").status_code, 404)


class ListTests(PageCase):
    def titles(self, **query):
        return [deal.title for deal in self.get("deal_list", **query).context["page"]]

    def test_deals_are_found_and_sorted(self):
        self.deal("Alpha", amount_one_time=900)
        self.deal("beta", amount_monthly=100)
        self.deal("Won one", stage="Won")
        self.deal("Not mine", organization=self.gamma)
        for query, titles in (
            ({"sort": "name"}, ["Alpha", "beta"]),
            ({"sort": "-name"}, ["beta", "Alpha"]),
            # 100 a month is worth more than 900 once.
            ({"sort": "-worth"}, ["beta", "Alpha"]),
            ({"state": "won"}, ["Won one"]),
            ({"state": "all", "sort": "name"}, ["Alpha", "beta", "Won one"]),
            ({"q": "alp"}, ["Alpha"]),
            ({"q": "not mine"}, []),
            ({"owner": str(self.agent.pk)}, []),
            ({"sort": "owner__password", "q": "alp"}, ["Alpha"]),
        ):
            with self.subTest(query=query):
                self.assertEqual(self.titles(**query), titles)

    def test_a_heading_sorts_the_other_way_the_second_time_and_keeps_the_rest(self):
        self.deal()
        page = self.get("deal_list", q="ser", sort="name", page="1")
        self.assertContains(
            page, 'aria-sort="ascending"><a class="sort-by" href="?q=ser&amp;sort=-name"'
        )

    def test_the_other_lists_sort_and_search_too(self):
        self.quote(), self.contract(status=Contract.ACTIVE), self.invoice()
        for name, sorts in (
            ("quote_list", ("name", "company", "status", "until", "total")),
            ("contract_list", ("name", "company", "status", "end")),
            ("invoice_list", ("name", "company", "status", "due", "total")),
        ):
            for sort in sorts:
                with self.subTest(name=name, sort=sort):
                    page = self.get(name, sort=f"-{sort}", q="bet")
                    self.assertEqual(len(page.context["page"]), 1)
            self.assertEqual(len(self.get(name, q="zzz").context["page"]), 0)

    def test_companies_show_what_is_late_and_are_found_by_their_people(self):
        person = self.contact(primary="on")
        self.invoice(settled=30)
        self.invoice("I-2", days=1)
        self.invoice("I-3", organization=self.gamma)
        [row] = self.get("company_list", q="young").context["page"]
        self.assertEqual((row.late, row.main_contact), (Decimal(70), person))
        ContactProfile.objects.create(user=self.ticket(self.gamma).created_by)
        self.assertEqual(len(self.get("company_list", q="@").context["page"]), 1)


class CompanyTabTests(PageCase):
    def test_every_topic_has_its_own_rows(self):
        mine = {
            "deals": self.deal(),
            "quotes": self.quote(),
            "contracts": self.contract(),
            "invoices": self.invoice(),
            "people": self.contact(),
        }
        self.deal(organization=self.gamma)
        self.quote("Q-2", organization=self.gamma)
        self.contract("C-2", organization=self.gamma)
        self.invoice("I-2", organization=self.gamma)
        for topic, row in mine.items():
            with self.subTest(topic=topic):
                page = self.get("company_topic", "beta", topic)
                self.assertEqual(list(page.context["page"]), [row])
                [tab] = [tab for tab in page.context["tabs"] if tab["active"]]
                self.assertEqual((tab["label"].lower(), tab["count"]), (topic, 1))
                self.assertEqual(self.get("company_topic", "gamma", topic).status_code, 404)
        self.assertEqual(self.client.get("/crm/company/beta/secrets/").status_code, 404)

    def test_the_overview_leaves_out_what_is_over(self):
        self.deal(stage="Won"), self.invoice(status=Invoice.PAID)
        self.contract(status=Contract.CANCELLED)
        page = self.get("company_detail", "beta").context
        self.assertEqual([len(page[key]) for key in ("deals", "unpaid", "contracts")], [0, 0, 0])
        kept = self.deal(), self.invoice("I-2"), self.contract("C-2", status=Contract.ACTIVE)
        page = self.get("company_detail", "beta").context
        found = tuple(page[key][0] for key in ("deals", "unpaid", "contracts"))
        self.assertEqual(found, kept)


class ChainTests(PageCase):
    def rows(self, item):
        return [step.row for step in chain(item)]

    def test_every_item_shows_the_same_way_from_deal_to_invoice(self):
        deal = self.deal()
        self.quote("Q-1", deal=deal, status=Quote.DECLINED)
        quote = self.quote("Q-2", deal=deal, status=Quote.ACCEPTED)
        self.quote("Q-3", deal=deal)
        contract = self.contract(quote=quote)
        invoice = self.invoice()
        InvoiceLine.objects.create(invoice=invoice, contract=contract, unit_price=100)
        credit = self.invoice("I-2", credit_of=invoice)
        whole = [deal, quote, contract, invoice]
        for item in whole:
            with self.subTest(item=item):
                self.assertEqual(self.rows(item), whole)
                self.assertEqual([s.row for s in chain(item) if s.current], [item])
        self.assertEqual(self.rows(credit), [deal, quote, contract, credit])

    def test_a_one_time_quote_is_billed_without_a_contract(self):
        quote = self.quote(status=Quote.ACCEPTED)
        line = QuoteLine.objects.create(quote=quote, unit_price=100)
        steps = chain(quote)
        self.assertEqual([bool(step.add) for step in steps], [False, False, False, True])
        invoice = self.invoice()
        InvoiceLine.objects.create(invoice=invoice, quote_line=line, unit_price=100)
        self.assertEqual(self.rows(invoice), [None, quote, None, invoice])
        self.assertEqual(self.rows(quote), [None, quote, None, invoice])

    def test_only_a_next_step_that_follows_can_be_added(self):
        deal = self.deal()
        self.assertEqual([bool(step.add) for step in chain(deal)], [False, True, False, False])
        quote = self.quote(deal=deal, subtotal_monthly=10)
        self.assertFalse(any(step.add for step in chain(quote)))
        quote.status = Quote.ACCEPTED
        quote.save()
        for step in chain(quote):
            if step.add:
                self.assertEqual(self.client.get(step.add).status_code, 200)
        self.assertEqual([bool(step.add) for step in chain(quote)], [False, False, True, True])

    def test_nothing_of_another_company_is_shown(self):
        deal = self.deal()
        self.quote(deal=deal, organization=self.gamma)
        self.assertEqual(self.rows(deal), [deal, None, None, None])

    def test_the_detail_pages_show_it(self):
        task = Activity.objects.create(organization=self.org_b, kind="task", subject="Call")
        for name, row in (
            ("deal_detail", self.deal()),
            ("quote_detail", self.quote()),
            ("contract_detail", self.contract()),
            ("invoice_detail", self.invoice()),
        ):
            with self.subTest(name=name):
                self.assertContains(self.get(name, row.pk), 'class="crm-step is-current"')
        self.assertContains(self.get("activity_edit", task.pk), "Call")
