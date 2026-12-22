"""The books in QuickBooks and Xero: what is sent there, and that it is sent once."""

import copy
import io
import json
import re
import urllib.error
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qs, parse_qsl, urlsplit

from django.db import connection
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from apps.notifications.models import Notification
from apps.tenancy.models import OrganizationMembership

from .accounting import PROVIDERS, queue, sync
from .accounting.client import as_sent
from .invoices import create, credit, issue, pay, receive, unpay, void
from .models import AccountingConnection, CatalogItem, CompanyProfile, Invoice, SyncedRow, TaxRate
from .test_invoices import row
from .tests import CrmCase

ENV = {
    "QBO_CLIENT_ID": "qbo-id",
    "QBO_CLIENT_SECRET": "qbo-secret",
    "XERO_CLIENT_ID": "xero-id",
    "XERO_CLIENT_SECRET": "xero-secret",
    "OAUTH_REDIRECT_BASE": "https://testserver",
}


class Books:
    """A service that remembers what it was sent. *plan* has what goes wrong next:
    a status to answer with, or "lost" to do the thing and not answer."""

    def __init__(self):
        self.calls, self.plan, self.things = [], [], {}
        self.token, self.refresh, self.signed_out = "access-1", "refresh-1", []

    def open(self, request, timeout, *, allow_private):
        url = urlsplit(request.full_url)
        query, body = dict(parse_qsl(url.query)), request.data
        if "token" in url.path or "revocation" in url.path:
            return self.answer(self.tokens(url.path, dict(parse_qsl(body.decode()))))
        body = json.loads(body) if body else None
        # As it came: the books add to what they keep.
        self.calls.append((request.get_method(), url.path, query, copy.deepcopy(body)))
        self.headers = request.headers
        if request.headers["Authorization"] != f"Bearer {self.token}":
            self.fail(401)
        trouble = self.plan.pop(0) if self.plan else None
        if isinstance(trouble, int):
            self.fail(trouble)
        done = self.serve(request.get_method(), url.path, query, body)
        if trouble == "lost":
            raise TimeoutError
        return self.answer(done)

    def tokens(self, path, fields):
        if "revo" in path:
            self.signed_out.append(fields["token"])
            return {}
        if fields.get("refresh_token", self.refresh) != self.refresh or fields.get("code") == "bad":
            self.fail(400, {"error": "invalid_grant", "error_description": "secret refresh-1"})
        self.asked = fields
        number = int(self.token.split("-")[1]) + 1
        self.token, self.refresh = f"access-{number}", f"refresh-{number}"
        return {"access_token": self.token, "refresh_token": self.refresh, "expires_in": 3600}

    def fail(self, code, body=None):
        raise urllib.error.HTTPError(
            "https://x", code, "no", {}, io.BytesIO(json.dumps(body or {}).encode())
        )

    def answer(self, data):
        return io.BytesIO(json.dumps(data).encode())

    def new(self, kind, **data):
        remote_id = str(len(self.things) + 101)
        self.things[remote_id] = {"kind": kind, "id": remote_id} | data
        return self.things[remote_id]

    def of(self, kind):
        return [thing for thing in self.things.values() if thing["kind"] == kind]

    def sent(self, path):
        """The bodies of what was written to *path*."""
        return [body for method, at, _, body in self.calls if method != "GET" and at.endswith(path)]


class FakeQuickBooks(Books):
    country = "US"

    def serve(self, method, path, query, body):
        kind = path.rsplit("/", 1)[-1]
        if "/companyinfo/" in path:
            return {"CompanyInfo": {"CompanyName": "Ada Consulting", "Country": self.country}}
        if kind == "query":
            return {"QueryResponse": self.find(query["query"])}
        if method == "GET":
            return self.wrap(self.things.get(kind) or self.fail(400, self.missing()))
        if "Id" in body:
            there = self.things[body["Id"]]
            assert body["SyncToken"] == there["SyncToken"]
            there |= {**body, "SyncToken": str(int(there["SyncToken"]) + 1)}
            there["gone"] = query.get("operation")
            if there["gone"]:
                there["kind"] += "-gone"
            return self.wrap(there)
        name = {"customer": "Customer", "creditmemo": "CreditMemo"}.get(kind, kind.capitalize())
        lines = body.get("Line", ())
        if name in ("Invoice", "CreditMemo"):
            tax = body.get("TxnTaxDetail", {}).get("TotalTax", 0)
            body["TotalAmt"] = body["Balance"] = sum(line["Amount"] for line in lines) + tax
        for line in lines if name == "Payment" else ():
            self.things[line["LinkedTxn"][0]["TxnId"]]["Balance"] -= line["Amount"]
        thing = self.new(name, SyncToken="0", **body)
        return self.wrap(thing)

    def wrap(self, thing):
        return {thing["kind"].removesuffix("-gone"): thing | {"Id": thing["id"]}}

    def missing(self):
        return {"Fault": {"Error": [{"code": "610", "Message": "Object Not Found"}]}}

    def find(self, text):
        kind = re.match(r"select \* from (\w+)", text)[1]
        lists = {
            "Preferences": [{"CurrencyPrefs": {"HomeCurrency": {"value": "USD"}}}],
            "Item": [{"Id": "20", "Name": "Hours", "Type": "Service"}],
            "Account": [{"Id": "35", "Name": "Checking", "AccountType": "Bank"}],
            "TaxCode": [{"Id": "5", "Name": "20% S"}, {"Id": "6", "Name": "No VAT"}],
        }
        wanted = dict(re.findall(r"(\w+) = '((?:[^'\\]|\\.)*)'", text))
        wanted = {name: value.replace("\\'", "'") for name, value in wanted.items()}
        customer = wanted.pop("CustomerRef", None)
        rows = [
            thing | {"Id": thing["id"]}
            for thing in self.of(kind)
            if all(thing.get(name) == value for name, value in wanted.items())
            and customer in (None, thing.get("CustomerRef", {}).get("value"))
        ]
        return {kind: lists.get(kind) or rows}


class FakeXero(Books):
    def serve(self, method, path, query, body):
        if path == "/connections":
            return [{"tenantId": "ten-1", "tenantType": "ORGANISATION"}]
        parts = path.removeprefix("/api.xro/2.0/").split("/")
        kind = parts[0]
        own = {"Name": "Ada Consulting", "BaseCurrency": "USD", "CountryCode": "GB"}
        lists = {
            "Organisation": {"Organisations": [own]},
            "Accounts": {
                "Accounts": [
                    {"Code": "200", "Name": "Sales", "Class": "REVENUE", "Status": "ACTIVE"}
                    | {"AccountID": "acc-1", "Type": "SALES"},
                    {"Name": "Bank", "Type": "BANK", "Status": "ACTIVE", "AccountID": "acc-2"},
                ]
            },
            "TaxRates": {
                "TaxRates": [
                    {"TaxType": "OUT", "Name": "20%", "EffectiveRate": 20.0}
                    | {"Status": "ACTIVE", "CanApplyToRevenue": True},
                    {"TaxType": "NONE", "Name": "No tax", "EffectiveRate": 0.0}
                    | {"Status": "ACTIVE", "CanApplyToRevenue": True},
                ]
            },
        }
        if kind in lists:
            return lists[kind]
        ids = {"Contacts": "ContactID", "Invoices": "InvoiceID", "CreditNotes": "CreditNoteID"}
        name = ids.get(kind, "PaymentID")
        if method == "GET":
            if len(parts) > 1:
                return {kind: [self.things.get(parts[1]) or self.fail(404)]}
            asked = next(iter(query.values()))
            return {kind: [row for row in self.of(kind) if self.named(row) in asked]}
        if len(parts) > 2:
            for given in body["Allocations"]:
                there = self.things[given["Invoice"]["InvoiceID"]]
                there["AmountDue"] -= given["Amount"]
                there["CreditNotes"].append({"CreditNoteID": parts[1]})
            return body
        sent = body if len(parts) > 1 else body[kind][0]
        if len(parts) > 1 or name in sent:
            there = self.things[sent.get(name) or parts[1]]
            there |= sent
            return {kind: [there]}
        if kind in ("Invoices", "CreditNotes"):
            total = sum(
                row["Quantity"] * row["UnitAmount"] + row["TaxAmount"] for row in sent["LineItems"]
            )
            sent |= {"Total": total, "AmountDue": total, "DateString": sent["Date"] + "T00:00:00"}
            sent |= {"Payments": [], "CreditNotes": []}
        thing = self.new(kind, **sent)
        thing[name] = thing["id"]
        if kind == "Payments":
            there = self.things[sent["Invoice"]["InvoiceID"]]
            there["AmountDue"] -= sent["Amount"]
            there["Payments"].append({"PaymentID": thing["id"]})
        return {kind: [thing]}

    def named(self, thing):
        return thing.get("Name") or thing.get("InvoiceNumber") or thing.get("CreditNoteNumber")


class AccountingCase(CrmCase):
    provider, books_class = "qbo", FakeQuickBooks
    maps = {"item": "20", "bank": "35", "tax": {}, "items": {}}

    def setUp(self):
        super().setUp()
        self.books = self.books_class()
        self.enterContext(patch.dict("os.environ", ENV))
        self.enterContext(patch("apps.crm.accounting.client.open_url", self.books.open))
        self.connection = AccountingConnection.objects.create(
            provider=self.provider,
            remote_id="123",
            name="Ada Consulting",
            country="US",
            access_token="access-1",
            refresh_token="refresh-1",
            expires_at=timezone.now() + timedelta(hours=1),
            since=timezone.localdate(),
            maps=self.maps,
        )

    def sent_invoice(self, *lines):
        return issue(create(self.org_b, list(lines) or [row("100", tax="20")], self.admin_a))

    def rows(self, **data):
        return self.connection.rows.filter(**data)

    def states(self):
        return {(one.kind, one.state) for one in self.rows()}

    def later(self):
        """Let everything that waits be due."""
        self.rows().update(next_attempt=timezone.now())


class LineTests(SimpleTestCase):
    def test_quantity_times_price_is_always_the_amount(self):
        plain = row("80", "2.5")
        self.assertEqual(as_sent(plain), ("Work", Decimal("2.5"), Decimal("80")))
        for line in (row("9.99", "0.33"), row("100", "3")):
            line.discount = Decimal(10) if line.quantity == 3 else 0
            text, quantity, price = as_sent(line)
            self.assertEqual(quantity * price, line.net)
        self.assertEqual(text, "Work (3 × 100, 10% off)")


class QuickBooksTests(AccountingCase):
    def test_an_invoice_and_its_company(self):
        CompanyProfile.objects.create(
            organization=self.org_b, billing_email="pay@beta.com", city="Oslo"
        )
        invoice = self.sent_invoice(row("80", "2", tax="25"), row("9.99", "0.33"))
        self.assertEqual(self.books.calls, [])
        self.assertEqual(sync.run(), 1)
        [customer], [sent] = self.books.sent("/customer"), self.books.sent("/invoice")
        self.assertEqual(
            customer,
            {
                "DisplayName": self.org_b.name,
                "CompanyName": self.org_b.name,
                "PrimaryEmailAddr": {"Address": "pay@beta.com"},
                "BillAddr": {"City": "Oslo"},
            },
        )
        self.assertEqual(sent["DocNumber"], invoice.number)
        self.assertEqual(sent["DueDate"], invoice.due_date.isoformat())
        self.assertEqual(sent["CustomerRef"], {"value": self.books.of("Customer")[0]["id"]})
        self.assertEqual(sent["TxnTaxDetail"], {"TotalTax": 40.0})
        self.assertEqual(
            sent["Line"],
            [
                {
                    "DetailType": "SalesItemLineDetail",
                    "Description": "Work",
                    "Amount": 160.0,
                    "SalesItemLineDetail": {
                        "ItemRef": {"value": "20"},
                        "Qty": 2.0,
                        "UnitPrice": 80.0,
                        "TaxCodeRef": {"value": "TAX"},
                    },
                },
                {
                    "DetailType": "SalesItemLineDetail",
                    "Description": "Work (0.33 × 9.99)",
                    "Amount": 3.3,
                    "SalesItemLineDetail": {
                        "ItemRef": {"value": "20"},
                        "Qty": 1.0,
                        "UnitPrice": 3.3,
                        "TaxCodeRef": {"value": "NON"},
                    },
                },
            ],
        )
        self.assertEqual({call[2]["minorversion"] for call in self.books.calls}, {"75"})
        self.assertEqual(self.states(), {("company", "done"), ("invoice", "done")})
        self.assertFalse(self.rows().exclude(note="").exists())
        calls = len(self.books.calls)
        self.assertEqual(sync.run(), 0)
        self.assertEqual(len(self.books.calls), calls)

    def test_payments(self):
        invoice = self.sent_invoice()
        first = pay(invoice, Decimal("50"), user=self.admin_a, reference="x" * 60)
        receive(invoice, Decimal("90"), external_id="pi_1", method="card")
        self.assertEqual(sync.run(), 3)
        one, two = self.books.sent("/payment")
        target = {"TxnId": self.books.of("Invoice")[0]["id"], "TxnType": "Invoice"}
        self.assertEqual(one["Line"], [{"Amount": 50.0, "LinkedTxn": [target]}])
        self.assertEqual(one["DepositToAccountRef"], {"value": "35"})
        self.assertEqual(one["PaymentRefNum"], "x" * 21)
        # More than was open: the rest is on the client's account.
        self.assertEqual((two["TotalAmt"], two["Line"][0]["Amount"]), (90.0, 70.0))
        unpay(first)
        self.assertEqual(sync.run(), 1)
        self.assertEqual(self.books.of("Payment-gone")[0]["PrivateNote"], one["PrivateNote"])
        self.assertEqual(len(self.books.of("Payment")), 1)

    def test_a_credit_note_is_taken_off_its_invoice(self):
        invoice = self.sent_invoice()
        issue(credit(invoice, self.admin_a))
        self.assertEqual(sync.run(), 3)
        [note], [sent] = self.books.of("CreditMemo"), self.books.sent("/payment")
        self.assertNotIn("DueDate", note)
        self.assertEqual(sent["TotalAmt"], 0)
        self.assertEqual(
            [(line["Amount"], line["LinkedTxn"][0]["TxnType"]) for line in sent["Line"]],
            [(120.0, "Invoice"), (120.0, "CreditMemo")],
        )

    def test_a_credit_for_a_paid_invoice_and_its_refund(self):
        invoice = self.sent_invoice()
        pay(invoice, Decimal("120"), user=self.admin_a)
        sync.run()
        issue(credit(invoice, self.admin_a))
        pay(invoice, Decimal("120"), user=self.admin_a)
        sync.run()
        self.assertEqual(len(self.books.of("CreditMemo")), 1)
        self.assertEqual(len(self.books.of("Payment")), 1)
        [taken] = self.rows(kind="payment", note__contains="paid already")
        self.assertEqual((taken.state, taken.remote_id), ("done", ""))
        [refund] = self.rows(state="failed")
        self.assertIn("by hand", refund.note)

    def test_voids(self):
        invoice = self.sent_invoice()
        never = self.sent_invoice()
        void(never, "typo")
        sync.run()
        self.assertEqual(len(self.books.of("Invoice")), 1)
        void(invoice, "typo")
        self.assertEqual(sync.run(), 1)
        self.assertEqual(self.books.of("Invoice-gone")[0]["gone"], "void")

    def test_billing_details_follow_and_keep_what_we_do_not_know(self):
        data = {"name": "Beta", "status": "client", "payment_terms_days": 30, "city": "Bergen"}
        self.post("company_edit", "beta", data=data)
        self.assertFalse(self.rows().exists())
        self.sent_invoice()
        sync.run()
        self.assertEqual(self.post("company_edit", "beta", data=data).status_code, 302)
        self.assertEqual(sync.run(), 1)
        changed = self.books.sent("/customer")[-1]
        self.assertEqual((changed["sparse"], changed["SyncToken"]), (True, "0"))
        self.assertEqual(changed["BillAddr"], {"City": "Bergen"})
        self.assertNotIn("PrimaryEmailAddr", changed)

    def test_a_customer_that_is_there_is_used(self):
        self.org_b.name = "O'Neil: Sons"
        self.org_b.save()
        there = self.books.new("Customer", DisplayName="O'Neil Sons", SyncToken="4")
        self.sent_invoice()
        sync.run()
        self.assertEqual(self.books.sent("/customer"), [])
        self.assertEqual(self.books.of("Invoice")[0]["CustomerRef"], {"value": there["id"]})

    def test_outside_the_us_every_rate_has_a_code(self):
        self.connection.country = "GB"
        self.connection.maps = self.maps | {"tax": {"20": "5"}}
        self.connection.save()
        self.sent_invoice(row("100", tax="20.000"))
        self.sent_invoice(row("100", tax="5"))
        sync.run()
        [sent] = self.books.sent("/invoice")
        self.assertEqual(sent["GlobalTaxCalculation"], "TaxExcluded")
        self.assertNotIn("TxnTaxDetail", sent)
        self.assertEqual(sent["Line"][0]["SalesItemLineDetail"]["TaxCodeRef"], {"value": "5"})
        self.assertIn("5%", self.rows(state="failed").get().note)
        # What they added up is not what the client was sent.
        self.assertIn("check the tax", self.rows(kind="invoice", state="done").get().note)


class XeroTests(AccountingCase):
    provider, books_class = "xero", FakeXero
    maps = {"item": "200", "bank": "acc-2", "tax": {"20": "OUT", "0": "NONE"}, "items": {}}

    def test_an_invoice_a_payment_and_its_removal(self):
        invoice = self.sent_invoice(row("80", "2", tax="20"))
        payment = pay(invoice, Decimal("50"), user=self.admin_a)
        self.assertEqual(sync.run(), 2)
        [contact] = self.books.sent("/Contacts")
        self.assertEqual(contact, {"Contacts": [{"Name": self.org_b.name}]})
        sent = self.books.sent("/Invoices")[0]["Invoices"][0]
        self.assertEqual(
            sent,
            {
                "Type": "ACCREC",
                "InvoiceNumber": invoice.number,
                "Contact": {"ContactID": self.books.of("Contacts")[0]["id"]},
                "Date": invoice.issue_date.isoformat(),
                "DueDate": invoice.due_date.isoformat(),
                "LineAmountTypes": "Exclusive",
                "Status": "AUTHORISED",
                "LineItems": [
                    {
                        "Description": "Work",
                        "Quantity": 2.0,
                        "UnitAmount": 80.0,
                        "AccountCode": "200",
                        "TaxType": "OUT",
                        "TaxAmount": 32.0,
                    }
                ],
            },
        )
        self.assertEqual(self.books.headers["Xero-tenant-id"], "123")
        self.assertTrue(self.books.headers["Idempotency-key"])
        [there] = self.books.of("Payments")
        self.assertEqual((there["Amount"], there["Account"]), (50.0, {"AccountID": "acc-2"}))
        unpay(payment)
        sync.run()
        self.assertEqual(self.books.of("Payments")[0]["Status"], "DELETED")

    def test_credits_and_voids(self):
        invoice, other = self.sent_invoice(), self.sent_invoice()
        issue(credit(invoice, self.admin_a))
        void(other, "typo")
        sync.run()
        [note] = self.books.of("CreditNotes")
        [there] = self.books.of("Invoices")
        self.assertEqual(note["Type"], "ACCRECCREDIT")
        self.assertEqual(
            (there["AmountDue"], there["CreditNotes"]), (0, [{"CreditNoteID": note["id"]}])
        )
        third = self.sent_invoice()
        sync.run()
        void(third, "typo")
        sync.run()
        self.assertEqual(self.books.of("Invoices")[1]["Status"], "VOIDED")

    def test_more_than_was_open_is_left_to_somebody(self):
        receive(self.sent_invoice(), Decimal("150"), external_id="pi_1", method="card")
        sync.run()
        self.assertIn("120", self.rows(state="failed").get().note)
        self.assertEqual(self.books.of("Payments"), [])

    def test_an_answer_that_got_lost_is_not_sent_twice(self):
        # Of every call in turn, the answer goes missing after the thing was done.
        for calls in range(12):
            with self.subTest(calls=calls):
                self.books.things.clear()
                self.rows().delete()
                Invoice.objects.filter(credit_of=None).update(issue_date=date(2020, 1, 1))
                invoice = self.sent_invoice()
                pay(invoice, Decimal("50"), user=self.admin_a)
                self.books.plan = [None] * calls + ["lost"]
                for _ in range(4):
                    self.later()
                    sync.run()
                self.assertEqual({one.state for one in self.rows()}, {"done"})
                for kind in ("Contacts", "Invoices", "Payments"):
                    self.assertEqual(len(self.books.of(kind)), 1, kind)


class SameForQuickBooks(AccountingCase):
    def test_an_answer_that_got_lost_is_not_sent_twice(self):
        for calls in range(12):
            with self.subTest(calls=calls):
                self.books.things.clear()
                self.rows().delete()
                invoice = self.sent_invoice()
                pay(invoice, Decimal("50"), user=self.admin_a)
                self.books.plan = [None] * calls + ["lost"]
                for _ in range(4):
                    self.later()
                    sync.run()
                self.assertEqual({one.state for one in self.rows()}, {"done"})
                for kind in ("Customer", "Invoice", "Payment"):
                    self.assertEqual(len(self.books.of(kind)), 1, kind)


class WorkerTests(AccountingCase):
    def test_a_new_token_after_a_401_and_only_once(self):
        self.sent_invoice()
        self.books.token = "access-7"
        self.assertEqual(sync.run(), 1)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.access_token, "access-8")
        self.assertEqual(self.connection.refresh_token, "refresh-8")
        self.assertEqual(self.books.asked["refresh_token"], "refresh-1")

    def test_a_token_that_ends_soon_is_replaced_first(self):
        AccountingConnection.objects.update(expires_at=timezone.now() + timedelta(seconds=30))
        self.sent_invoice()
        self.assertEqual(sync.run(), 1)
        self.assertEqual(self.books.token, "access-2")

    def test_a_lost_sign_in_stops_it_and_admins_hear_once(self):
        self.sent_invoice()
        self.books.token, self.books.refresh = "access-7", "refresh-7"
        self.assertEqual((sync.run(), sync.run()), (0, 0))
        self.connection.refresh_from_db()
        self.assertIn("Connect it again", self.connection.problem)
        self.assertNotIn("refresh", self.connection.problem)
        told = Notification.objects.filter(recipient=self.boss)
        self.assertEqual(told.count(), 1)
        self.assertFalse(Notification.objects.filter(recipient__in=[self.agent, self.admin_b]))
        self.assertEqual(self.states(), {("invoice", "waiting")})

    def test_it_waits_longer_and_longer_and_then_gives_up(self):
        self.sent_invoice()
        waits = []
        for _ in range(sync.MAX_ATTEMPTS):
            self.books.plan = [503]
            self.later()
            before = timezone.now()
            sync.run()
            one = self.rows().get()
            waits.append(round((one.next_attempt - before).total_seconds() / 60))
        self.assertEqual(waits[:10], [2, 4, 8, 16, 32, 64, 128, 256, 360, 360])
        self.assertEqual((one.state, one.attempts), ("failed", sync.MAX_ATTEMPTS))
        self.assertEqual(Notification.objects.filter(recipient=self.boss).count(), 1)

    def test_a_refusal_is_shown_and_not_repeated(self):
        self.sent_invoice()
        self.books.serve = lambda *args: self.books.fail(
            400, {"Fault": {"Error": [{"Detail": "Bad item", "code": "2500"}]}}
        )
        key = self.rows().get().key
        sync.run()
        one = self.rows().get()
        self.assertEqual((one.state, one.note), ("failed", "QuickBooks refused it: Bad item"))
        self.assertNotEqual(one.key, key)
        calls = len(self.books.calls)
        sync.run()
        self.assertEqual(len(self.books.calls), calls)

    def test_what_changes_while_it_is_sent_goes_again(self):
        invoice = self.sent_invoice()
        serve = self.books.serve

        def meanwhile(method, path, query, body):
            if body and "Line" in body:
                self.books.serve = serve
                void(Invoice.objects.get(pk=invoice.pk), "typo")
            return serve(method, path, query, body)

        self.books.serve = meanwhile
        sync.run()
        self.assertEqual(self.rows(kind="invoice").get().state, "waiting")
        sync.run()
        self.assertEqual(self.books.of("Invoice"), [])
        self.assertEqual(self.rows(kind="invoice").get().state, "done")

    def test_a_payment_waits_for_its_invoice(self):
        pay(self.sent_invoice(), Decimal("50"), user=self.admin_a)
        self.rows(kind="invoice").update(state="failed")
        sync.run()
        self.assertIn("Waits for INV-", self.rows(kind="payment").get().note)
        queue.again(self.rows(kind="invoice").values_list("pk", flat=True))
        sync.run()
        sync.run()
        self.assertEqual(self.rows(kind="payment").get().state, "done")

    def test_one_at_a_time_and_not_without_business_or_settings(self):
        self.sent_invoice()
        ours = AccountingConnection.objects
        ours.update(busy_until=timezone.now() + timedelta(minutes=1))
        self.assertEqual(sync.run(), 0)
        ours.update(busy_until=timezone.now() - timedelta(minutes=1), since=None)
        self.assertEqual(sync.run(), 0)
        ours.update(since=timezone.localdate())
        with patch("apps.licensing.service.has_feature", return_value=False):
            self.assertEqual(sync.run(), 0)
        self.assertEqual(self.books.calls, [])
        self.assertEqual(sync.run(), 1)
        self.assertIsNone(ours.get().busy_until)

    def old_one(self):
        invoice = self.sent_invoice()
        self.rows().delete()
        Invoice.objects.filter(pk=invoice.pk).update(issue_date=date(2020, 1, 1))
        return Invoice.objects.get(pk=invoice.pk)

    def test_invoices_from_before_are_left_out_with_their_payments(self):
        old = self.old_one()
        pay(old, Decimal("50"), user=self.admin_a)
        void(self.old_one(), "typo")
        self.assertFalse(self.rows().exists())
        void(self.sent_invoice(), "typo")
        self.rows().delete()
        queue.catch_up(self.connection)
        self.assertEqual(self.rows().count(), 1)


class PageTests(AccountingCase):
    def page(self, name="accounting", **query):
        return self.get(name, **query)

    def sign_in(self, provider="qbo", **query):
        page = self.post("accounting_connect", data={"provider": provider})
        url = urlsplit(page.context["url"])
        asked = {name: value[0] for name, value in parse_qs(url.query).items()}
        query = {"code": "good", "state": asked["state"], "realmId": "456"} | query
        return asked, self.get("accounting_callback", **query)

    def test_connecting_quickbooks(self):
        self.post("accounting_off", data={})
        self.assertEqual(self.books.signed_out, ["refresh-1"])
        self.assertContains(self.page(), "https://testserver/crm/settings/accounting/callback/")
        asked, answer = self.sign_in()
        self.assertRedirects(answer, reverse("crm:accounting"))
        self.assertEqual(asked["scope"], "com.intuit.quickbooks.accounting")
        self.assertEqual(self.books.asked["redirect_uri"], asked["redirect_uri"])
        books = AccountingConnection.current()
        self.assertEqual(
            (books.remote_id, books.name, books.since), ("456", "Ada Consulting", None)
        )
        with connection.cursor() as cursor:
            cursor.execute("select access_token, refresh_token from crm_accountingconnection")
            self.assertNotIn("refresh-", str(cursor.fetchall()))
        # Nothing goes there before somebody said where to.
        self.sent_invoice()
        self.assertFalse(SyncedRow.objects.filter(connection=books).exists())
        wrong = self.post("accounting", data={"since": "2020-01-01", "item": "999"})
        self.assertIn("item", wrong.context["form"].errors)
        self.post("accounting", data={"since": "2020-01-01", "item": "20", "bank": ""})
        self.assertEqual(sync.run(), 1)

    def test_connecting_xero(self):
        self.books = FakeXero()
        self.post("accounting_off", data={})
        with patch("apps.crm.accounting.client.open_url", self.books.open):
            asked, _ = self.sign_in("xero")
            self.assertEqual(asked["code_challenge_method"], "S256")
            self.assertTrue(self.books.asked["code_verifier"])
            self.assertIn("offline_access", asked["scope"])
            TaxRate.objects.create(name="VAT", percent=20)
            form = self.page().context["form"]
            self.assertEqual((form.initial["tax_20"], form.initial["tax_0"]), ("OUT", "NONE"))
            data = {"since": "2020-01-01", "item": "200", "bank": "acc-2", "tax_0": "NONE"}
            item = CatalogItem.objects.create(name="Audit", unit_price=5)
            self.post("accounting", data=data | {"tax_20": "OUT", f"sold_{item.pk}": "200"})
        books = AccountingConnection.current()
        self.assertEqual(books.remote_id, "ten-1")
        self.assertEqual(books.maps["tax"], {"0": "NONE", "20": "OUT"})
        self.assertEqual(books.maps["items"], {str(item.pk): "200"})

    def test_sign_ins_that_are_not_ours(self):
        self.post("accounting_off", data={})
        self.assertEqual(self.get("accounting_callback", code="good", state="x").status_code, 400)
        for query in ({"realmId": "1/../2"}, {"code": "bad"}):
            self.sign_in(**query)
            self.assertIsNone(AccountingConnection.current())
        asked, _ = self.sign_in()
        again = self.get("accounting_callback", code="good", state=asked["state"], realmId="456")
        self.assertEqual(again.status_code, 400)

    def test_books_in_another_currency_are_refused(self):
        self.post("accounting_off", data={})
        with self.settings(CRM_CURRENCY="EUR"):
            _, answer = self.sign_in()
        self.assertContains(self.client.get(answer.url), "Its books are in USD")
        self.assertIsNone(AccountingConnection.current())
        self.assertEqual(len(self.books.signed_out), 2)

    def test_the_same_books_go_on_where_they_were(self):
        invoice = self.sent_invoice()
        sync.run()
        self.post("accounting_off", data={})
        self.assertEqual(sync.run(), 0)
        void(invoice, "typo")
        self.sent_invoice()
        self.sign_in(realmId="123")
        self.assertEqual(AccountingConnection.objects.count(), 1)
        sync.run()
        self.assertEqual(len(self.books.of("Invoice")), 1)
        self.assertEqual(len(self.books.of("Invoice-gone")), 1)
        self.assertEqual(len(self.books.of("Customer")), 1)

    def test_only_the_consultancys_admins(self):
        for person in (self.agent, self.admin_b, self.person("cat", "customer", self.org_b)):
            self.client.force_login(person)
            for name in ("accounting", "accounting_log", "accounting_callback"):
                self.assertEqual(self.get(name).status_code, 403)
            for name in ("accounting", "accounting_connect", "accounting_off", "accounting_again"):
                self.assertEqual(self.post(name, data={}).status_code, 403)
        self.assertTrue(AccountingConnection.current())

    def test_the_log_and_trying_again(self):
        invoice = self.sent_invoice()
        self.rows().update(state="failed", note="<b>Bad</b> item")
        page = self.page("accounting_log")
        self.assertContains(page, "&lt;b&gt;Bad&lt;/b&gt; item")
        self.assertContains(self.get("invoice_detail", invoice.pk), "Not sent")
        one = self.rows().get()
        self.post("accounting_settle", one.pk, data={"by_hand": "1"})
        self.assertIn(self.admin_a.username, self.rows(state="done").get().note)
        self.rows().update(state="failed")
        self.post("accounting_settle", one.pk, data={})
        self.assertEqual(self.rows().get().state, "waiting")
        self.rows().update(state="failed")
        # Not on this client's team: the row is counted, and not shown.
        OrganizationMembership.objects.filter(user=self.admin_a, organization=self.org_b).delete()
        page = self.page("accounting_log")
        self.assertNotContains(page, invoice.number)
        self.assertContains(page, "1 more was not sent")
        self.assertEqual(self.post("accounting_settle", one.pk, data={}).status_code, 404)
        self.post("accounting_again", data={})
        self.assertEqual(self.rows().get().state, "waiting")

    def test_a_service_that_is_away_is_said_on_the_page(self):
        self.books.plan = [503]
        page = self.page()
        self.assertContains(page, "QuickBooks is busy (503)")
        self.assertIsNone(page.context["form"])

    def test_every_provider_has_a_name_in_the_model(self):
        names = {key: client.name for key, client in PROVIDERS.items()}
        self.assertEqual(names, dict(AccountingConnection.PROVIDERS))
