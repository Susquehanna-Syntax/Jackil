"""Card payments: what Stripe is asked for, and which of its calls we believe."""

import hashlib
import hmac
import io
import json
import time
import urllib.error
from decimal import Decimal
from threading import Barrier, Thread
from unittest.mock import patch
from urllib.parse import parse_qs

from django.db import connection
from django.test import (
    Client,
    SimpleTestCase,
    TransactionTestCase,
    override_settings,
    skipUnlessDBFeature,
)
from django.urls import reverse
from django.utils import timezone

from apps.notifications.models import Notification
from apps.tenancy.models import Organization

from . import stripe
from .invoices import create, credit, issue, pay, token, void
from .models import ContactProfile, CrmSettings, Invoice, Payment
from .test_invoices import row
from .tests import CrmCase

SECRET = "whsec_test"
KEY = "sk_test_abc"


def signed(body, secret=SECRET, at=None):
    at = int(time.time()) if at is None else at
    mac = hmac.new(secret.encode(), f"{at}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={at},v1={mac}"


def session_event(invoice, cents=10000, *, kind="checkout.session.completed", **data):
    data = {
        "id": "cs_1",
        "payment_intent": "pi_1",
        "payment_status": "paid",
        "amount_total": cents,
        "currency": "usd",
        "metadata": {"jackil_invoice": token(invoice)},
    } | data
    return {"type": kind, "data": {"object": data}}


class SignatureTests(SimpleTestCase):
    body = b'{"a": 1}'

    def test_only_what_stripe_signed_just_now(self):
        now = 1_800_000_000
        good = signed(self.body, at=now)
        mac = good.partition(",")[2]
        for header, body, at, expected in (
            (good, self.body, now, True),
            (good, self.body, now + 300, True),
            (good, self.body, now + 301, False),
            (good, self.body, now - 301, False),
            (good, self.body + b" ", now, False),
            (signed(self.body, "whsec_other", now), self.body, now, False),
            (f"t={now},v1={'0' * 64},{mac}", self.body, now, True),
            (f"t={now},v0={mac[3:]}", self.body, now, False),
            (f"t={now + 1},{mac}", self.body, now, False),
            (f"t={now},t={now},{mac}", self.body, now, False),
            (mac, self.body, now, False),
            (f"t=²,{mac}", self.body, now, False),
            (f"t={now},v1=é", self.body, now, False),
            ("", self.body, now, False),
        ):
            with self.subTest(header=header, at=at):
                self.assertIs(stripe.is_signed(body, header, SECRET, at), expected)
        self.assertFalse(stripe.is_signed(self.body, signed(self.body, "", now), "", now))

    def test_amounts_in_minor_units(self):
        for amount, currency, units in (
            ("10.99", "USD", 1099),
            ("500.00", "JPY", 500),
            ("5.25", "KWD", 5250),
            ("5.00", "ISK", 500),
        ):
            with self.subTest(currency=currency):
                self.assertEqual(stripe.minor(Decimal(amount), currency), units)
                self.assertEqual(stripe.major(units, currency), Decimal(amount))
        for currency in ("JPY", "UGX"):
            with self.assertRaises(stripe.StripeError):
                stripe.minor(Decimal("5.50"), currency)


class StripeCase(CrmCase):
    def setUp(self):
        super().setUp()
        own = CrmSettings.get_solo()
        own.stripe_secret_key, own.stripe_webhook_secret = KEY, SECRET
        own.save()
        self.visitor = Client(enforce_csrf_checks=True)

    def invoice(self, price="100"):
        return issue(create(self.org_b, [row(price)], self.admin_a))

    def hook(self, event, **headers):
        body = event if isinstance(event, bytes) else json.dumps(event).encode()
        headers = {"Stripe-Signature": signed(body)} | headers
        return self.visitor.post(
            reverse("quotes:stripe_webhook"),
            body,
            content_type="application/json",
            headers=headers,
        ).status_code

    def stripe_says(self, answer):
        """Stand in for Stripe. Yields the mock that got the request."""
        if not isinstance(answer, Exception):
            answer = io.BytesIO(json.dumps(answer).encode())
            return patch("apps.crm.stripe.open_url", return_value=answer)
        return patch("apps.crm.stripe.open_url", side_effect=answer)


class WebhookTests(StripeCase):
    def test_a_payment_counts_once(self):
        invoice = self.invoice()
        for _ in range(3):
            self.assertEqual(self.hook(session_event(invoice)), 200)
        payment = Payment.objects.get()
        self.assertEqual((payment.amount, payment.method), (100, "card"))
        self.assertEqual((payment.external_id, payment.created_by), ("pi_1", None))
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.balance), ("paid", 0))
        told = Notification.objects.filter(verb__contains="by card")
        self.assertEqual({note.recipient for note in told}, {self.admin_a, self.boss})
        self.assertEqual(told.count(), 2)

    def test_what_is_not_signed_changes_nothing(self):
        event = session_event(self.invoice())
        for header in ("", "t=1,v1=x", signed(b"other"), signed(json.dumps(event).encode(), at=1)):
            with self.subTest(header=header):
                self.assertEqual(self.hook(event, **{"Stripe-Signature": header}), 400)
        self.assertEqual(self.hook(b"not json"), 400)
        self.assertEqual(self.hook(b"x" * (512 * 1024 + 1)), 413)
        self.assertEqual(self.client.get(reverse("quotes:stripe_webhook")).status_code, 405)
        self.assertFalse(Payment.objects.exists())

    def test_other_events_are_fine_and_ignored(self):
        invoice = self.invoice()
        draft = create(self.org_b, [row()], self.admin_a)
        for event in (
            {"type": "customer.created"},
            [],
            {"type": "checkout.session.completed"},
            {"type": "checkout.session.completed", "data": {"object": []}},
            session_event(invoice, payment_status="unpaid"),
            session_event(invoice, metadata={}),
            session_event(invoice, metadata=None),
            session_event(invoice, metadata={"jackil_invoice": str(invoice.pk)}),
            session_event(invoice, metadata={"jackil_invoice": [1]}),
            session_event(invoice, amount_total="x"),
            session_event(invoice, currency="eur"),
            session_event(invoice, 0),
            session_event(draft),
        ):
            with self.subTest(event=event):
                self.assertEqual(self.hook(event), 200)
        self.assertFalse(Payment.objects.exists())

    def test_a_bank_debit_counts_when_it_has_arrived(self):
        invoice = self.invoice()
        self.hook(session_event(invoice, payment_status="unpaid"))
        self.assertFalse(Payment.objects.exists())
        self.hook(session_event(invoice, kind="checkout.session.async_payment_succeeded"))
        self.assertEqual(Payment.objects.get().amount, 100)

    def test_money_that_came_in_is_written_down_whatever_happened_since(self):
        invoice = self.invoice()
        pay(invoice, Decimal(30))
        self.hook(session_event(invoice))
        invoice.refresh_from_db()
        self.assertEqual((invoice.status, invoice.refund), ("paid", 30))
        self.assertTrue(Notification.objects.filter(verb__contains="paid more").exists())
        cancelled = self.invoice()
        void(cancelled, "Wrong")
        self.hook(session_event(cancelled, payment_intent="pi_2"))
        cancelled.refresh_from_db()
        self.assertEqual((cancelled.status, cancelled.payments.count()), ("void", 1))
        self.assertTrue(Notification.objects.filter(verb__contains="it is void").exists())

    def test_it_works_without_the_licence_but_not_when_it_is_off(self):
        invoice = self.invoice()
        with patch("apps.licensing.service.has_feature", return_value=False):
            self.assertEqual(self.hook(session_event(invoice)), 200)
        self.assertTrue(Payment.objects.exists())
        CrmSettings.objects.update(stripe_webhook_secret="")
        self.assertEqual(self.hook(session_event(invoice)), 404)


class PayTests(StripeCase):
    def url(self, invoice, name="invoice"):
        return reverse(f"quotes:{name}", args=[token(invoice)])

    def test_what_stripe_is_asked_for(self):
        invoice = self.invoice("150.50")
        pay(invoice, Decimal("50.25"))
        with self.stripe_says({"url": "https://checkout.stripe.com/c/1"}) as opened:
            answer = self.visitor.get(self.url(invoice, "invoice_pay"))
        self.assertRedirects(
            answer, "https://checkout.stripe.com/c/1", fetch_redirect_response=False
        )
        request = opened.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.stripe.com/v1/checkout/sessions")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {KEY}")
        sent = {name: value[0] for name, value in parse_qs(request.data.decode()).items()}
        self.assertEqual(sent["line_items[0][price_data][unit_amount]"], "10025")
        self.assertEqual(sent["line_items[0][price_data][currency]"], "usd")
        self.assertEqual((sent["mode"], sent["client_reference_id"]), ("payment", str(invoice.pk)))
        self.assertEqual(sent["metadata[jackil_invoice]"], token(invoice))
        self.assertTrue(sent["cancel_url"].endswith(self.url(invoice)))
        self.assertEqual(sent["success_url"], sent["cancel_url"] + "?paid=1")

    def test_its_links_open_for_somebody_signed_in_elsewhere(self):
        invoice = self.invoice()
        self.client.force_login(self.person("eve", "customer", self.gamma))
        for name in ("invoice", "invoice_file"):
            answer = self.client.get("/o/beta" + self.url(invoice, name))
            self.assertEqual(answer.status_code, 200)
        self.assertEqual(self.client.get("/o/beta/my/billing/").status_code, 404)
        self.assertEqual(self.client.get("/my/billing/").status_code, 200)

    def test_the_button_is_there_only_while_there_is_something_to_pay(self):
        invoice = self.invoice()
        link = self.url(invoice, "invoice_pay")
        self.assertContains(self.visitor.get(self.url(invoice)), link)
        thanks = self.visitor.get(self.url(invoice) + "?paid=1")
        self.assertContains(thanks, "once it is confirmed")
        self.assertNotContains(thanks, link)
        paid, cancelled = self.invoice(), self.invoice()
        pay(paid, Decimal(100))
        void(cancelled, "Wrong")
        note = issue(credit(self.invoice(), self.admin_a))
        for other in (paid, cancelled, note):
            with self.subTest(invoice=other.name), self.stripe_says({}) as opened:
                page = self.visitor.get(self.url(other))
                self.assertNotContains(page, "/pay/")
                answer = self.visitor.get(self.url(other, "invoice_pay"))
                self.assertRedirects(answer, self.url(other))
                opened.assert_not_called()
        CrmSettings.objects.update(stripe_secret_key="")
        self.assertNotContains(self.visitor.get(self.url(invoice)), link)

    def test_when_stripe_fails_the_client_reads_why_and_the_log_has_no_key(self):
        invoice = self.invoice()
        body = json.dumps({"error": {"code": "amount_too_small", "message": KEY}}).encode()
        for failure in (
            urllib.error.HTTPError("u", 400, "x", {}, io.BytesIO(body)),
            urllib.error.HTTPError("u", 401, KEY, {}, io.BytesIO(b"")),
            OSError(KEY),
        ):
            with (
                self.subTest(failure=type(failure)),
                self.stripe_says(failure),
                self.assertLogs("jackil.crm", "WARNING") as logs,
            ):
                page = self.visitor.get(self.url(invoice, "invoice_pay"))
                self.assertContains(page, "does not work right now", status_code=502)
                self.assertNotIn(KEY, "".join(logs.output) + page.content.decode())
        for answer in ({}, [], {"url": "javascript:x"}):
            with self.stripe_says(answer), self.assertLogs("jackil.crm", "WARNING"):
                page = self.visitor.get(self.url(invoice, "invoice_pay"))
                self.assertEqual(page.status_code, 502)

    def test_the_portal_shows_it_to_whoever_deals_with_us_there(self):
        invoice = self.invoice()
        person = self.contact()
        elsewhere = self.person("eve", "customer", self.gamma)
        link = reverse("quotes:my_invoice_pay", args=[invoice.pk])
        for someone in (person, elsewhere):
            self.client.force_login(someone)
            self.assertNotContains(self.client.get(reverse("quotes:billing")), link)
            self.assertEqual(self.client.get(link).status_code, 404)
        ContactProfile.objects.filter(user=person).update(billing_contact=True)
        self.client.force_login(person)
        self.assertContains(self.client.get(reverse("quotes:billing")), link)
        answer = self.client.get(link)
        self.assertRedirects(
            answer, self.url(invoice, "invoice_pay"), fetch_redirect_response=False
        )
        self.client.logout()
        self.assertEqual(self.client.get(link).status_code, 302)

    @override_settings(CRM_CURRENCY="JPY")
    def test_an_amount_the_currency_does_not_have_is_not_rounded(self):
        invoice = self.invoice("10.50")
        with self.stripe_says({}) as opened, self.assertLogs("jackil.crm", "WARNING"):
            page = self.visitor.get(self.url(invoice, "invoice_pay"))
        self.assertEqual(page.status_code, 502)
        opened.assert_not_called()


class SettingsTests(StripeCase):
    def test_only_the_consultancys_admins(self):
        for person, status in ((self.agent, 403), (self.admin_b, 403), (self.admin_a, 200)):
            self.client.force_login(person)
            with self.stripe_says({}):
                self.assertEqual(self.get("stripe").status_code, status)

    def test_a_key_is_tried_kept_sealed_and_never_shown(self):
        CrmSettings.objects.update(stripe_secret_key="", stripe_webhook_secret="")
        self.assertContains(self.post("stripe", data={"secret_key": ""}), "This is needed", count=2)
        data = {"secret_key": "rk_live_new", "webhook_secret": "whsec_new"}
        refused = urllib.error.HTTPError("u", 401, "x", {}, io.BytesIO(b""))
        with self.stripe_says(refused):
            self.assertContains(self.post("stripe", data=data), "does not accept this key")
        self.assertFalse(stripe.is_on())
        with self.stripe_says({}) as opened:
            self.assertEqual(self.post("stripe", data=data).status_code, 302)
        self.assertEqual(opened.call_args.args[0].full_url, "https://api.stripe.com/v1/balance")
        with connection.cursor() as cursor:
            cursor.execute("SELECT stripe_secret_key, stripe_webhook_secret FROM crm_crmsettings")
            self.assertTrue(all(value.startswith("enc1:") for value in cursor.fetchone()))
        with self.stripe_says({}):
            page = self.get("stripe")
        self.assertContains(page, "Connected<")
        self.assertNotContains(page, "rk_live_new")
        self.assertNotContains(page, "whsec_new")
        self.assertContains(page, "/crm/stripe/webhook/")
        # An empty field keeps what is there.
        with self.stripe_says({}):
            self.post("stripe", data={"webhook_secret": "whsec_newer"})
        own = CrmSettings.get_solo()
        self.assertEqual(own.stripe_secret_key, "rk_live_new")
        self.assertEqual(own.stripe_webhook_secret, "whsec_newer")

    def test_wrong_ones_are_refused_and_it_can_be_turned_off(self):
        for data in ({"secret_key": "pk_live_x"}, {"webhook_secret": "sk_test_x"}):
            with self.stripe_says({}):
                self.assertContains(self.post("stripe", data=data), "should start with")
        with self.stripe_says(OSError()):
            self.assertContains(self.get("stripe"), "could not be reached")
        self.post("stripe", data={"turn_off": "1"})
        self.assertFalse(stripe.is_on())

    def test_the_other_settings_leave_it_alone(self):
        page = self.get("settings")
        fields = page.context["form"].initial
        self.assertNotIn("stripe_secret_key", fields)
        data = {name: value for name, value in fields.items() if value is not None}
        self.assertEqual(self.post("settings", data=data).status_code, 302)
        self.assertTrue(stripe.is_on())


class RaceTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_the_same_event_twice_at_once_is_one_payment(self):
        home = Organization.default()
        invoice = Invoice.objects.create(
            organization=home,
            number="INV-9",
            status="sent",
            subtotal=100,
            due_date=timezone.localdate(),
        )
        together, results = Barrier(2), []

        def run():
            together.wait()
            try:
                results.append(stripe.handle(session_event(invoice)))
            finally:
                connection.close()

        threads = [Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(Payment.objects.count(), 1)
