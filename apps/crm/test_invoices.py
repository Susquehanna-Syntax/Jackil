"""Invoices: what gets on them, once, and what happens to them after that."""

import io
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier, Thread
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.inbox.models import OutboundEmail
from apps.notifications.models import Notification
from apps.tenancy.models import Organization
from apps.timetracking.models import TimeEntry

from .answers import answer
from .contracts import cancel, save, usage
from .drafts import draft_for, run
from .invoices import (
    address,
    aging,
    by_token,
    copy,
    create,
    credit,
    delete,
    issue,
    pay,
    remind,
    send,
    token,
    unpay,
    void,
)
from .invoices import save as save_invoice
from .models import (
    BilledTime,
    CompanyProfile,
    ContactProfile,
    Contract,
    CrmSettings,
    Invoice,
    InvoiceLine,
    Payment,
    TaxRate,
    days_list,
)
from .pdf import invoice_pdf
from .quotes import mark_sent
from .test_contracts import ContractCase, service
from .test_quotes import line
from .timeline import Timeline


def row(price="100", quantity="1", tax="0", text="Work"):
    return InvoiceLine(
        description=text,
        quantity=Decimal(quantity),
        unit_price=Decimal(price),
        tax_rate=Decimal(tax),
    )


class InvoiceCase(ContractCase):
    """Contracts here start on 1 January 2026, and it is 20 March 2026."""

    def setUp(self):
        self.enterContext(patch("apps.crm.contracts.timezone.now", return_value=self.started()))
        super().setUp()
        CrmSettings.objects.create(pk=1, name="Us", bill_time_from=date(2026, 1, 1))
        CompanyProfile.objects.create(
            organization=self.org_b, billing_email="bills@b.example", hourly_rate=80
        )

    @staticmethod
    def started():
        return timezone.make_aware(timezone.datetime(2026, 1, 1, 9))

    def on(self, day):
        super().on(day)
        for name in ("drafts", "invoices", "pdf"):
            mock = patch(f"apps.crm.{name}.timezone.localdate", side_effect=self.localdate(day))
            mock.start()
            self.addCleanup(mock.stop)

    @staticmethod
    def localdate(day):
        return lambda value=None: value.date() if value else day

    def drafted(self, user=None):
        invoice = draft_for(self.org_b, user)
        return [] if invoice is None else self.rows(invoice)

    def rows(self, invoice):
        return [
            (one.description, float(one.quantity), float(one.unit_price))
            for one in invoice.lines.all()
        ]

    def invoice(self, *lines, issued=True, **data):
        invoice = create(self.org_b, list(lines) or [row()], self.admin_a, **data)
        return issue(invoice, self.admin_a) if issued else invoice


class DraftTests(InvoiceCase):
    def test_a_retainer_pays_its_fee_before_and_its_extra_hours_after_the_month(self):
        TaxRate.objects.create(name="VAT", percent=20, is_default=True)
        self.contract(service(), monthly_fee=1000, hourly_rate=90, billing_day=5)
        self.on(date(2026, 1, 1))
        fee, services = ("Care, {} 2026", 1.0, 1000.0), ("Backups, {} 2026", 1.0, 33.0)

        def both(month):
            return [(text.format(month), *rest) for text, *rest in (fee, services)]

        self.on(date(2026, 1, 4))
        self.assertEqual(self.drafted(), [])
        self.on(date(2026, 1, 5))
        self.assertEqual(self.drafted(), both("January"))
        self.assertEqual(self.drafted(), [])
        self.time(date(2026, 1, 31), 12.5)
        self.time(date(2026, 2, 1), 3)
        self.on(date(2026, 2, 5))
        extra = ("Care: hours beyond the contract in January 2026", 2.5, 90.0)
        self.assertEqual(self.drafted(), [*both("February"), extra])
        invoice = Invoice.objects.latest("pk")
        self.assertEqual((invoice.subtotal, invoice.tax), (1258, 245))
        self.assertEqual((invoice.created_by, invoice.contact), (None, None))

    def test_time_written_down_late_is_billed_once_and_the_past_keeps_its_terms(self):
        contract = self.contract(monthly_fee=0, hourly_rate=90)
        self.time(date(2026, 1, 9), 11)
        self.on(date(2026, 2, 1))
        self.assertEqual([quantity for _, quantity, _ in self.drafted()], [1.0])
        self.time(date(2026, 1, 10), 2)
        contract.refresh_from_db()
        contract.included_hours = 1
        save(contract, [], self.admin_a)
        self.on(date(2026, 3, 1))
        self.assertEqual([quantity for _, quantity, _ in self.drafted()], [2.0])
        self.on(date(2026, 4, 1))
        self.assertEqual(self.drafted(), [])

    def test_a_block_is_paid_at_the_start_and_then_only_beyond_it(self):
        self.block(hourly_rate=100)
        self.on(date(2026, 1, 1))
        self.assertEqual(self.drafted(), [("Care: block of hours", 20.0, 100.0)])
        for month, hours, extra in ((1, 15, []), (2, 8, [3.0]), (3, 4, [4.0]), (4, 0, [])):
            if hours:
                self.time(date(2026, month, 28), hours)
            self.on(date(2026, month + 1, 1))
            self.assertEqual([quantity for _, quantity, _ in self.drafted()], extra, month)

    def test_one_that_ended_is_billed_once_more_for_its_last_hours(self):
        self.on(date(2026, 1, 1))
        contract = self.contract(monthly_fee=50, hourly_rate=90, end=date(2026, 2, 10))
        for month, expected in ((1, 1), (2, 1)):
            self.on(date(2026, month, 1))
            self.assertEqual(len(self.drafted()), expected)
        self.time(date(2026, 2, 10), 11)
        self.time(date(2026, 2, 11), 1)
        self.on(date(2026, 3, 1))
        rows = self.drafted()
        self.assertEqual([quantity for _, quantity, _ in rows], [1.0, 1.0])
        self.assertIn("beyond the contract in February", rows[0][0])
        self.on(date(2026, 5, 1))
        self.assertEqual(self.drafted(), [])
        contract.refresh_from_db()
        self.assertEqual(contract.billed_months.count(), 3)

    def test_months_nobody_ran_are_caught_up_and_older_ones_never_billed(self):
        self.contract(monthly_fee=50, start=date(2024, 6, 1))
        names = [text for text, *_ in self.drafted()]
        self.assertEqual(
            names, [f"Care, {month} 2026" for month in ("January", "February", "March")]
        )
        CompanyProfile.objects.create(organization=self.gamma)
        cancel(self.contract(organization=self.gamma, monthly_fee=50, start=date(2026, 6, 1)))
        self.on(date(2026, 8, 1))
        self.assertIsNone(draft_for(self.gamma))

    def test_time_without_a_contract_goes_by_ticket_and_rate(self):
        self.time(date(2025, 12, 31), 1)  # before the day we bill from
        self.time(date(2026, 1, 2), 1, billable=False)
        self.time(date(2026, 1, 2), 1, org=self.gamma)
        self.on(date(2026, 1, 1))
        self.contract(start=date(2026, 2, 1), end=date(2026, 2, 28), monthly_fee=0)
        self.on(date(2026, 3, 20))
        self.time(date(2026, 2, 3), 1)  # among the hours of the contract
        first = self.time(date(2026, 1, 2), 1.5, hourly_rate=120)
        TimeEntry.objects.create(
            ticket=first.ticket, user=self.agent, entry_date=date(2026, 3, 20), minutes=20
        )
        rows = self.drafted(self.admin_a)
        name = f"{first.ticket.display_key} T"
        self.assertEqual(rows, [(name, 1.5, 120.0), (name, 0.33, 80.0)])
        self.assertEqual(self.drafted(self.admin_a), [])
        # What is billed is not counted by a contract that comes later.
        self.on(date(2026, 1, 1))
        early = self.contract(end=date(2026, 1, 31))
        self.assertEqual(usage(early).used, 0)

    def test_the_monthly_run_leaves_today_alone_and_needs_a_contract(self):
        self.time(date(2026, 3, 19), 1)
        self.time(date(2026, 3, 20), 1)
        self.assertEqual((self.drafted(), run()), ([], 0))
        self.contract(service(), kind="recurring")
        self.assertEqual(run(), 1)
        rows = self.rows(Invoice.objects.get())
        self.assertEqual(len([one for one in rows if one[2] == 80]), 1)
        self.assertEqual(run(), 0)
        told = Notification.objects.filter(verb__contains="ready to be checked")
        self.assertEqual({note.recipient for note in told}, {self.admin_a, self.boss})

    def test_a_fixed_fee_includes_the_time(self):
        self.contract(kind="fixed", monthly_fee=700)
        self.time(date(2026, 3, 2), 5)
        self.assertEqual(len(self.drafted(self.admin_a)), 3)

    def test_too_many_tickets_become_one_line_a_rate(self):
        for _ in range(3):
            self.time(date(2026, 3, 2), 0.5)
        with patch("apps.crm.drafts.MAX_TIME_LINES", 2):
            self.assertEqual(self.drafted(self.admin_a), [("Work by the hour", 1.5, 80.0)])
        self.assertEqual(BilledTime.objects.count(), 3)

    def test_accepted_quotes_bill_their_one_time_lines_once(self):
        quote = mark_sent(
            self.quote(line("10", discount="50"), line("5", recurring=True), valid_until=date.max)
        )
        self.assertEqual(self.drafted(self.admin_a), [])
        answer(quote, accepted=True, name="Cy")
        self.assertEqual(self.drafted(self.admin_a), [("Work", 1.0, 10.0)])
        self.assertEqual(Invoice.objects.get().total, 5)
        self.assertEqual(self.drafted(self.admin_a), [])
        with self.assertRaises(IntegrityError), transaction.atomic():
            twin = row()
            twin.invoice, twin.quote_line = Invoice.objects.get(), quote.lines.first()
            twin.save()

    def test_one_that_fails_marks_nothing_and_does_not_stop_the_others(self):
        self.contract(monthly_fee=5)
        CompanyProfile.objects.create(organization=self.gamma)
        self.contract(monthly_fee=5, organization=self.gamma)
        real = create

        def broken(organization, *args, **data):
            if organization == self.org_b:
                raise RuntimeError
            return real(organization, *args, **data)

        with patch("apps.crm.drafts.create", broken), self.assertLogs("jackil.crm", "ERROR"):
            self.assertEqual(run(), 1)
        self.assertEqual(run(), 1)
        self.assertEqual(len(self.rows(Invoice.objects.get(organization=self.org_b))), 3)


class EditTests(InvoiceCase):
    def test_a_line_that_is_kept_stays_tied_to_its_time(self):
        for hours in (1, 2):
            self.time(date(2026, 3, 2), hours)
        invoice = draft_for(self.org_b, self.admin_a)
        first, second = invoice.lines.all()
        changed = row("70", text="Better words")
        changed.kept = first.pk
        other = self.invoice(issued=False)
        foreign = row("1")
        foreign.kept = other.lines.get().pk
        save_invoice(invoice, [foreign, changed])
        self.assertEqual([text for text, *_ in self.rows(invoice)], ["Work", "Better words"])
        self.assertEqual(invoice.total, 71)
        self.assertEqual(BilledTime.objects.get().line_id, first.pk)
        self.assertEqual(other.lines.count(), 1)
        # The time of the line that is gone can be billed again.
        self.assertEqual([quantity for _, quantity, _ in self.drafted(self.admin_a)], [2.0])

    def test_a_deleted_draft_gives_back_time_but_not_the_month(self):
        self.contract(monthly_fee=50, start=date(2026, 3, 1))
        self.time(date(2026, 2, 2), 1)
        delete(draft_for(self.org_b, self.admin_a))
        self.assertEqual(len(self.drafted(self.admin_a)), 1)
        with self.assertRaisesMessage(ValidationError, "sent already"):
            delete(self.invoice())


class IssueTests(InvoiceCase):
    def test_the_number_comes_with_sending_and_leaves_no_gap(self):
        first, second = self.invoice(issued=False), self.invoice(issued=False)
        self.assertEqual((first.number, first.name), (None, f"Draft {first.pk}"))
        empty = create(self.org_b, [], self.admin_a)
        with self.assertRaisesMessage(ValidationError, "at least one line"):
            issue(empty)
        second = issue(second)
        with patch("apps.crm.invoices.invoice_pdf", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                issue(first)
        first = issue(first)
        self.assertEqual((second.number, first.number), ("INV-2026-0001", "INV-2026-0002"))
        self.assertEqual((first.issue_date, first.due_date), (date(2026, 3, 20), date(2026, 4, 19)))
        kept = bytes(first.pdf)
        for change in (issue, delete, lambda one: save_invoice(one, [row("1")])):
            with self.assertRaisesMessage(ValidationError, "sent already"):
                change(first)
        first.refresh_from_db()
        self.assertEqual((first.total, bytes(first.pdf)), (100, kept))

    def test_nothing_to_pay_is_paid(self):
        self.assertEqual(self.invoice(row("0")).status, "paid")

    def test_the_pdf_says_what_matters(self):
        CrmSettings.objects.update(payment_details="Bank 12-34")
        invoice = self.invoice(row("10", "2", tax="5"), notes="Thanks")
        text = invoice_pdf(invoice, plain=True).decode("latin-1")
        for part in ("INV-2026-0001", "19 April 2026", "Beta", "$21.00", "Bank 12-34", "Thanks"):
            self.assertIn(part, text)
        note = issue(credit(invoice, self.admin_a))
        text = invoice_pdf(note, plain=True).decode("latin-1")
        self.assertIn("Credit note", text)
        self.assertIn("INV-2026-0001", text)
        self.assertNotIn("Bank 12-34", text)


class MoneyTests(InvoiceCase):
    def test_payments_add_up(self):
        invoice = self.invoice()
        for amount in (0, -5, Decimal("100.01")):
            with self.assertRaisesMessage(ValidationError, "up to 100"):
                pay(invoice, amount)
        part = pay(invoice, Decimal("40"), user=self.agent, method="cash", reference="r")
        invoice.refresh_from_db()
        self.assertEqual((invoice.state, invoice.balance), ("partial", 60))
        with self.assertRaisesMessage(ValidationError, "credit note instead"):
            void(invoice, "x")
        pay(invoice, Decimal("60"))
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.balance), ("paid", 0))
        with self.assertRaisesMessage(ValidationError, "nothing to pay"):
            pay(invoice, 1)
        unpay(part)
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.balance), ("sent", 40))
        with self.assertRaisesMessage(ValidationError, "draft already"):
            pay(self.invoice(issued=False), 1)
        online = pay(invoice, 40, external_id="pi_1")
        with self.assertRaisesMessage(ValidationError, "by hand"):
            unpay(online)

    def test_void_keeps_the_number_and_the_time(self):
        self.time(date(2026, 3, 2), 1)
        invoice = issue(draft_for(self.org_b, self.admin_a))
        invoice = void(invoice, "Wrong company")
        self.assertEqual((invoice.number, invoice.status), ("INV-2026-0001", "void"))
        self.assertEqual(self.drafted(self.admin_a), [])
        again = copy(invoice, self.agent)
        self.assertEqual((again.status, again.total, again.created_by), ("draft", 80, self.agent))
        self.assertEqual(issue(again).number, "INV-2026-0002")
        with self.assertRaisesMessage(ValidationError, "void already"):
            pay(invoice, 1)

    def test_a_credit_note_takes_off_the_invoice(self):
        invoice = self.invoice(row("100", tax="10"))
        with self.assertRaisesMessage(ValidationError, "was sent"):
            credit(self.invoice(issued=False), self.admin_a)
        note = credit(invoice, self.admin_a)
        save_invoice(note, [row("30")])
        invoice.refresh_from_db()
        self.assertEqual(invoice.balance, 110)
        note = issue(note, self.admin_a)
        invoice.refresh_from_db()
        self.assertEqual((note.number, note.state), ("INV-2026-0002", "credited"))
        self.assertEqual((invoice.balance, invoice.state), (80, "partial"))
        with self.assertRaisesMessage(ValidationError, "left to credit"):
            issue(credit(invoice, self.admin_a))
        with self.assertRaisesMessage(ValidationError, "by hand"):
            unpay(Payment.objects.get())
        for act in (lambda: credit(note, None), lambda: pay(note, 1)):
            with self.assertRaises(ValidationError):
                act()

    def test_what_was_paid_too_much_goes_back(self):
        invoice = self.invoice()
        pay(invoice, 100)
        issue(credit(invoice, self.admin_a))
        invoice.refresh_from_db()
        self.assertEqual((invoice.balance, invoice.status), (-100, "paid"))
        self.assertEqual(pay(invoice, 100).amount, -100)
        invoice.refresh_from_db()
        self.assertEqual((invoice.balance, invoice.status), (0, "paid"))

    def test_the_aging_table(self):
        CompanyProfile.objects.create(organization=self.gamma)
        for days in (0, 1, 30, 31, 60, 90, 91):
            invoice = self.invoice()
            due = date(2026, 3, 20) - timedelta(days=days)
            Invoice.objects.filter(pk=invoice.pk).update(due_date=due)
        pay(invoice, 25)
        create(self.gamma, [row("7")], None)
        issue(create(self.gamma, [row("7")], None))
        names, rows, totals = aging(Invoice.objects.all())
        self.assertEqual(len(names), 5)
        self.assertEqual(
            [(one["company"], one["amounts"]) for one in rows],
            [(self.org_b, [100, 200, 200, 100, 75]), (self.gamma, [7, 0, 0, 0, 0])],
        )
        self.assertEqual(totals, [107, 200, 200, 100, 75, 682])
        self.assertEqual(aging(Invoice.objects.none())[1:], ([], [0] * 6))


class MailTests(InvoiceCase):
    def mails(self):
        return list(OutboundEmail.objects.order_by("pk").values_list("to_addr", "subject"))

    def test_it_goes_to_the_billing_address_with_the_pdf_and_a_link(self):
        invoice = send(self.invoice(issued=False), self.admin_a)
        mail = OutboundEmail.objects.get()
        self.assertEqual(mail.to_addr, "bills@b.example")
        self.assertIn("INV-2026-0001", mail.subject)
        self.assertEqual(mail.attachments[0][0], "INV-2026-0001.pdf")
        self.assertIn(f"/q/invoice/{token(invoice)}/", mail.body)
        send(invoice)
        self.assertEqual((len(self.mails()), Invoice.objects.get().number), (2, invoice.number))
        with self.assertRaisesMessage(ValidationError, "is void"):
            send(void(invoice, "x"))

    def test_without_an_address_it_stays_a_draft(self):
        CompanyProfile.objects.update(billing_email="")
        invoice = self.invoice(issued=False)
        with self.assertRaisesMessage(ValidationError, "no billing email"):
            send(invoice)
        person = self.contact()
        ContactProfile.objects.filter(user=person).update(billing_contact=True)
        self.assertEqual(address(self.invoice(issued=False)), person.email)
        invoice.refresh_from_db()
        self.assertEqual(invoice.status, "draft")

    def test_reminders_go_out_once_for_each_day(self):
        invoice = self.invoice(terms_days=0)
        self.invoice(terms_days=0, issued=False)
        paid = self.invoice(terms_days=0)
        pay(paid, 100)
        expected = {21: 0, 22: 0, 23: 1, 24: 0, 29: 0, 30: 1, 31: 0}
        for day, count in expected.items():
            self.on(date(2026, 3, day))
            self.assertEqual(remind(), count, day)
        self.on(date(2026, 6, 1))
        call_command("crm_generate_invoices", stdout=io.StringIO())
        self.assertEqual((len(self.mails()), remind()), (3, 0))
        self.assertIn("overdue", self.mails()[0][1])
        self.assertEqual(invoice.reminders.count(), 3)

    def test_after_a_break_only_the_last_reminder_goes_out(self):
        self.invoice(terms_days=0)
        self.on(date(2026, 4, 5))
        self.assertEqual((remind(), remind(), len(self.mails())), (1, 0, 1))
        CrmSettings.objects.update(reminder_days="")
        self.on(date(2026, 6, 5))
        self.assertEqual(remind(), 0)

    def test_the_days_in_the_settings(self):
        self.assertEqual(days_list("10, 3,3,"), [3, 10])
        for wrong in ("x", "0", "-1", "366", "3;4", "²"):
            with self.assertRaises(ValidationError):
                days_list(wrong)

    def test_a_link_is_signed_and_never_for_a_draft(self):
        invoice, draft = self.invoice(), self.invoice(issued=False)
        self.assertEqual(by_token(token(invoice)), invoice)
        self.assertIsNone(by_token(token(draft)))
        for wrong in ("", "~", str(invoice.pk), f"{draft.pk}~{token(invoice).split('~')[1]}"):
            self.assertIsNone(by_token(wrong))


class PageTests(InvoiceCase):
    def body(self, *rows, **data):
        return self.form(*rows) | {"terms_days": 14} | data

    def test_from_what_is_open_to_paid(self):
        person = self.contact()
        self.time(date(2026, 3, 2), 1)
        self.post("invoice_create", "beta", data={"open": "1"})
        invoice = Invoice.objects.get()
        kept = invoice.lines.get().pk
        page = self.get("invoice_edit", invoice.pk)
        self.assertContains(page, f'value="{kept}"')
        self.assertContains(page, f">{person.get_full_name()}</option>")
        data = self.body({"kept": kept, "unit_price": 50}, {"unit_price": 7})
        self.post("invoice_edit", invoice.pk, data=data)
        invoice.refresh_from_db()
        self.assertEqual((invoice.total, invoice.terms_days), (57, 14))
        self.assertEqual(BilledTime.objects.get().line_id, kept)
        self.assertContains(self.get("invoice_detail", invoice.pk), "bills@b.example")
        self.post("invoice_send", invoice.pk, data={})
        self.assertRedirects(
            self.get("invoice_edit", invoice.pk),
            reverse("crm:invoice_detail", args=[invoice.pk]),
        )
        pay = {"date": "2026-03-20", "method": "bank"}
        for wrong in ({"amount": 58}, {"amount": -1}, {"amount": 5, "method": "credit"}):
            page = self.post("payment_create", invoice.pk, data=pay | wrong)
            self.assertTrue(page.context["form"].errors, wrong)
        self.post("payment_create", invoice.pk, data=pay | {"amount": 57})
        self.assertContains(self.get("invoice_detail", invoice.pk), "Paid")
        kinds = [entry["kind"] for entry in Timeline(self.org_b)[:9]]
        self.assertIn("payment", kinds)
        self.assertIn("invoice", kinds)
        self.assertContains(self.get("company_topic", "beta", "invoices"), "INV-2026-0001")

    def test_nothing_to_bill_makes_no_draft(self):
        page = self.client.post(
            reverse("crm:invoice_create", args=["beta"]), {"open": "1"}, follow=True
        )
        self.assertContains(page, "nothing to bill")
        self.assertFalse(Invoice.objects.exists())
        self.post("invoice_create", "beta", data={})
        self.post("invoice_delete", Invoice.objects.get().pk, data={})
        self.assertFalse(Invoice.objects.exists())

    def test_only_an_admin_takes_back_what_was_billed(self):
        invoice = self.invoice()
        payment = pay(self.invoice(), 5)
        self.client.force_login(self.agent)
        page = self.get("invoice_detail", invoice.pk)
        for name in ("invoice_void", "invoice_credit"):
            url = reverse(f"crm:{name}", args=[invoice.pk])
            self.assertNotContains(page, url)
            self.assertEqual(self.client.post(url, {"reason": "x"}).status_code, 403)
        self.assertEqual(self.post("payment_delete", payment.pk, data={}).status_code, 403)
        self.client.force_login(self.admin_a)
        self.post("payment_delete", payment.pk, data={})
        self.post("invoice_credit", invoice.pk, data={})
        self.assertEqual(Invoice.objects.latest("pk").credit_of, invoice)
        self.post("invoice_void", invoice.pk, data={"reason": "Wrong"})
        self.assertContains(self.get("invoice_detail", invoice.pk), "Wrong")
        self.post("invoice_copy", invoice.pk, data={})
        self.assertEqual(Invoice.objects.latest("pk").status, "draft")

    def test_lists(self):
        late = self.invoice(terms_days=0)
        self.on(date(2026, 3, 25))
        draft, paid = self.invoice(issued=False), self.invoice()
        pay(paid, 100)
        for status, expected in (
            ("", {late, draft, paid}),
            ("draft", {draft}),
            ("open", {late}),
            ("overdue", {late}),
            ("paid", {paid}),
            ("nonsense", {late, draft, paid}),
        ):
            page = self.get("invoice_list", status=status)
            self.assertEqual(set(page.context["page"]), expected, status)
        self.assertContains(self.get("receivables"), "$100.00")
        self.assertEqual(self.get("invoice_file", draft.pk)["Content-Type"], "application/pdf")

    def test_the_client_reads_it_by_link_or_signed_in(self):
        invoice, draft = self.invoice(), self.invoice(issued=False)
        self.client.logout()
        url = reverse("quotes:invoice", args=[token(invoice)])
        page = self.client.get(url)
        self.assertContains(page, "To pay by 19 April 2026")
        self.assertIn("no-store", page["Cache-Control"])
        self.assertEqual(self.client.get(f"{url}pdf/").content, bytes(invoice.pdf))
        for wrong in (token(draft), "x", f"{invoice.pk}~x"):
            wrong = reverse("quotes:invoice", args=[wrong])
            self.assertEqual(self.client.get(wrong).status_code, 404)
        self.client.force_login(self.admin_a)
        person = self.contact()
        self.client.force_login(person)
        mine = reverse("quotes:my_invoice_file", args=[invoice.pk])
        self.assertEqual(self.client.get(mine).status_code, 404)
        ContactProfile.objects.filter(user=person).update(billing_contact=True)
        self.assertEqual(self.client.get(mine).content, bytes(invoice.pdf))
        page = self.client.get(reverse("quotes:billing"))
        self.assertContains(page, "INV-2026-0001")
        self.assertNotContains(page, "Draft")
        hidden = reverse("quotes:my_invoice_file", args=[draft.pk])
        self.assertEqual(self.client.get(hidden).status_code, 404)


class TimeEntryTests(InvoiceCase):
    def test_billed_time_cannot_be_deleted(self):
        entry = self.time(date(2026, 3, 2), 1)
        draft = draft_for(self.org_b, self.admin_a)
        self.client.force_login(self.admin_b)
        url = reverse("timetracking:ticket-time-delete", args=[entry.pk])
        self.client.post(url)
        self.assertTrue(TimeEntry.objects.filter(pk=entry.pk).exists())
        delete(draft)
        self.client.post(url)
        self.assertFalse(TimeEntry.objects.filter(pk=entry.pk).exists())


class RaceTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_people_at_once_bill_and_pay_once(self):
        home = Organization.default()
        user = User.objects.create_user("racer", role="admin", organization=home)
        CrmSettings.objects.get_or_create(pk=1)
        Contract.objects.create(
            organization=home,
            title="Care",
            number="C-1",
            kind="fixed",
            status="active",
            start=timezone.localdate(),
            monthly_fee=100,
            activated_at=timezone.now(),
            billing_day=1,
        )

        def twice(act):
            together, results = Barrier(2), []

            def one():
                together.wait()
                try:
                    results.append(act() is not None)
                except ValidationError:
                    results.append(False)
                connection.close()

            threads = [Thread(target=one) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            return sorted(results)

        self.assertEqual(twice(lambda: draft_for(home, user)), [False, True])
        invoice = Invoice.objects.get()
        self.assertEqual(twice(lambda: issue(invoice)), [False, True])
        self.assertEqual(twice(lambda: pay(invoice, 100)), [False, True])
        invoice.refresh_from_db()
        self.assertEqual((invoice.settled, invoice.status), (100, "paid"))
