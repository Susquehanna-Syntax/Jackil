"""Quotes: their sums and numbers, their versions and their PDF."""

import io
import re
from datetime import timedelta
from decimal import Decimal
from threading import Barrier, Thread

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .models import CatalogItem, CrmSettings, Quote, QuoteLine, Sequence, TaxRate
from .numbers import take
from .pdf import quote_pdf
from .quotes import duplicate, mark_sent, replaced_by, revise, save, totals
from .tests import CrmCase
from .timeline import Timeline


def line(price="100", quantity="1", discount="0", tax="0", recurring=False, text="Work"):
    return QuoteLine(
        description=text,
        quantity=Decimal(quantity),
        unit_price=Decimal(price),
        discount=Decimal(discount),
        tax_rate=Decimal(tax),
        recurring=recurring,
    )


def picture(size=(40, 20), kind="PNG"):
    out = io.BytesIO()
    Image.new("RGB", size, "red").save(out, kind)
    return out.getvalue()


class TotalsTests(SimpleTestCase):
    def test_each_line_is_rounded_half_up(self):
        for given, net, tax in (
            (line("0.01", "0.50"), "0.01", "0.00"),  # 0.005
            (line("1.35", "1", "10"), "1.22", "0.00"),  # 1.215
            (line("10", "3", "33.333"), "20.00", "0.00"),  # 20.0001
            (line("100", "1", "0", "8.875"), "100.00", "8.88"),  # 8.875
            (line("99.99", "2.5", "100", "20"), "0.00", "0.00"),
        ):
            with self.subTest(line=given.unit_price):
                self.assertEqual((given.net, given.tax), (Decimal(net), Decimal(tax)))

    def test_sums_are_of_the_rounded_lines_and_monthly_apart(self):
        lines = [line("0.33", tax="10") for _ in range(3)]  # tax 0.033 each, not 0.099
        lines += [line("50", tax="6", recurring=True), line("5", tax="20", recurring=True)]
        self.assertEqual(
            {name: str(amount) for name, amount in totals(lines).items()},
            {
                "subtotal_one_time": "0.99",
                "tax_one_time": "0.09",
                "subtotal_monthly": "55.00",
                "tax_monthly": "4.00",
            },
        )


class QuoteCase(CrmCase):
    def quote(self, *lines, **data):
        data = {
            "organization": self.org_b,
            "title": "New server",
            "valid_until": timezone.localdate() + timedelta(days=10),
        } | data
        return save(Quote(**data), list(lines) or [line()], self.admin_a)

    def form(self, *rows, **data):
        body = {
            "title": "Backup",
            "valid_until": "2030-01-31",
            "lines-TOTAL_FORMS": len(rows),
            "lines-INITIAL_FORMS": 0,
        }
        for n, row in enumerate(rows):
            row = {"description": "Work", "quantity": 1, "unit_price": 10} | row
            row = {"discount": 0, "tax_rate": 0} | row
            body |= {f"lines-{n}-{name}": value for name, value in row.items()}
        return body | data


class VersionTests(QuoteCase):
    def test_numbers_follow_each_other_and_a_failed_one_leaves_no_gap(self):
        year = timezone.localdate().year
        first = self.quote()
        with self.assertRaises(RuntimeError), transaction.atomic():
            self.quote()
            raise RuntimeError
        second = self.quote()
        self.assertEqual([first.number, second.number], [f"Q-{year}-0001", f"Q-{year}-0002"])
        save(second, [line()], self.agent)
        self.assertEqual((second.number, second.created_by), (f"Q-{year}-0002", self.admin_a))

    def test_a_sent_one_stays_as_it_is_and_a_new_version_replaces_it(self):
        quote = mark_sent(self.quote(line("10"), line("20", recurring=True)))
        kept = bytes(quote.pdf)
        self.assertTrue(kept.startswith(b"%PDF"))
        for change in (lambda: save(quote, [line("1")], self.admin_a), lambda: mark_sent(quote)):
            with self.assertRaisesMessage(ValidationError, "sent already"):
                change()
        second = revise(quote, self.agent)
        self.assertEqual((second.number, second.version), (quote.number, 2))
        self.assertEqual((second.name, second.status), (f"{quote.number} v2", "draft"))
        self.assertEqual((second.total_one_time, second.total_monthly), (10, 20))
        self.assertEqual((second.sent_at, bytes(second.pdf)), (None, b""))
        save(second, [line("5")], self.agent)
        quote.refresh_from_db()
        self.assertEqual((quote.lines.count(), bytes(quote.pdf)), (2, kept))
        self.assertEqual((replaced_by(quote), replaced_by(second)), (second, None))
        with self.assertRaisesMessage(ValidationError, "newer version"):
            revise(quote, self.agent)
        with self.assertRaisesMessage(ValidationError, "draft already"):
            revise(second, self.agent)

    def test_a_copy_is_a_quote_of_its_own(self):
        old = self.quote(line(tax="6", discount="5"), valid_until=timezone.localdate())
        copy = duplicate(old, self.agent)
        self.assertNotEqual(copy.number, old.number)
        self.assertEqual((copy.version, copy.title, copy.created_by), (1, old.title, self.agent))
        self.assertEqual(copy.total_one_time, old.total_one_time)
        self.assertEqual(copy.valid_until, timezone.localdate() + timedelta(days=30))

    def test_what_cannot_be_sent(self):
        empty = self.quote()
        empty.lines.all().delete()
        late = self.quote(valid_until=timezone.localdate() - timedelta(days=1))
        for quote in (empty, late):
            page = self.client.post(reverse("crm:quote_sent", args=[quote.pk]), follow=True)
            self.assertContains(page, "Mark as sent")
            quote.refresh_from_db()
            self.assertEqual(quote.status, "draft")

    def test_one_nobody_answered_expires(self):
        late, still = mark_sent(self.quote()), mark_sent(self.quote())
        draft = self.quote(valid_until=timezone.localdate() - timedelta(days=5))
        Quote.objects.filter(pk=late.pk).update(valid_until=timezone.localdate() - timedelta(1))
        call_command("crm_reminders", stdout=io.StringIO())
        found = [Quote.objects.get(pk=quote.pk).status for quote in (late, still, draft)]
        self.assertEqual(found, ["expired", "sent", "draft"])


class RaceTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_nobody_gets_the_same_number(self):
        together, taken = Barrier(6), []

        def run():
            together.wait()
            for _ in range(5):
                taken.append(take("race"))
            connection.close()

        threads = [Thread(target=run) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(taken), list(range(1, 31)))
        self.assertEqual(Sequence.objects.get(name="race").last, 30)


class PageTests(QuoteCase):
    def test_writing_and_changing_one(self):
        rows = [
            {"description": "Setup", "unit_price": "99.99", "quantity": "2.5", "tax_rate": "6"},
            {"description": "Gone", "DELETE": "on"},
            {"description": "Backup", "unit_price": "30", "recurring": "on"},
        ]
        # Whatever a browser says the sums are is not read.
        added = self.post("quote_create", "beta", data=self.form(*rows, subtotal_one_time="1"))
        quote = Quote.objects.get()
        self.assertRedirects(added, reverse("crm:quote_detail", args=[quote.pk]))
        self.assertEqual(
            (quote.subtotal_one_time, quote.tax_one_time, quote.total_monthly),
            (Decimal("249.98"), Decimal("15.00"), 30),
        )
        self.assertContains(self.get("quote_detail", quote.pk), "$264.98")
        self.assertContains(self.get("quote_edit", quote.pk), 'value="2.5"')
        rows = [{"description": "Backup"}, {"description": "Setup"}]
        self.post("quote_edit", quote.pk, data=self.form(*rows) | {"lines-INITIAL_FORMS": 2})
        self.assertEqual([one.description for one in quote.lines.all()], ["Backup", "Setup"])
        mark_sent(quote)
        self.post("quote_edit", quote.pk, data=self.form())
        self.assertEqual(quote.lines.count(), 2)

    def test_what_makes_no_sense_is_refused(self):
        big = {"quantity": "99999999", "unit_price": "9999999999"}
        for row in (
            {"quantity": "0"},
            {"unit_price": "-1"},
            {"discount": "101"},
            {"tax_rate": "-1"},
            {"quantity": "NaN"},
            {"description": ""},
            big,
        ):
            with self.subTest(row=row):
                page = self.post("quote_create", "beta", data=self.form(row))
                self.assertContains(page, "Not saved yet")
        page = self.post("quote_create", "beta", data=self.form(contact=self.agent.pk))
        self.assertContains(page, "Not saved yet")
        self.assertFalse(Quote.objects.exists())
        self.assertFalse(Sequence.objects.filter(last__gt=0).exists())

    def test_one_from_a_deal_and_from_the_list(self):
        self.assertRedirects(
            self.get("quote_new", company="beta"), reverse("crm:quote_create", args=["beta"])
        )
        self.assertEqual(self.get("quote_new", company="gamma").status_code, 404)
        self.quote(title="Shown")
        self.quote(title="Hidden", organization=self.gamma)
        for page in (self.get("quote_list"), self.get("company_topic", "beta", "quotes")):
            self.assertContains(page, "Shown")
            self.assertNotContains(page, "Hidden")
        self.assertNotContains(self.get("quote_list", status="sent"), "Shown")

    def test_the_buttons_go_from_draft_to_a_new_version(self):
        quote = self.quote()
        self.assertEqual(
            self.client.get(reverse("crm:quote_sent", args=[quote.pk])).status_code, 405
        )
        self.post("quote_sent", quote.pk, data={})
        self.assertEqual([e["kind"] for e in Timeline(self.org_b)[:5]], ["quote"])
        self.assertContains(self.get("quote_detail", quote.pk), "New version")
        self.post("quote_revise", quote.pk, data={})
        page = self.get("quote_detail", quote.pk)
        self.assertContains(page, "A newer version")
        self.assertNotContains(page, reverse("crm:quote_revise", args=[quote.pk]))
        self.post("quote_duplicate", quote.pk, data={})
        self.assertEqual(Quote.objects.count(), 3)


class PdfTests(QuoteCase):
    def text(self, quote):
        """The words of the PDF, written with a font that keeps them readable."""
        raw = quote_pdf(quote, plain=True).decode("latin-1")
        return " ".join(re.findall(r"\((.*?)(?<!\\)\) Tj", raw))

    def test_it_has_the_lines_the_sums_and_the_terms(self):
        own = CrmSettings.get_solo()
        own.name, own.address, own.tax_id = "Our Firm", "1 Main St\nHarrisburg", "12-345"
        own.save()
        quote = self.quote(
            line("1000", "2", "10", "6", text="Migration"),
            line("45", recurring=True, text="Monitoring"),
            terms="Half up front.",
        )
        text = self.text(quote)
        for words in ("Our Firm", "Harrisburg", "12-345", "Beta", quote.number, "draft"):
            self.assertIn(words, text)
        for words in ("Migration", "10%", "6%", "$1,800.00", "$108.00", "$1,908.00"):
            self.assertIn(words, text)
        for words in ("Every month", "Monitoring", "$45.00", "Half up front."):
            self.assertIn(words, text)

    def test_the_same_quote_is_the_same_file(self):
        quote = self.quote(line(text="Größe, łódź, 5 €"), line(text="x" * 400))
        self.assertEqual(quote_pdf(quote), quote_pdf(quote))

    def test_what_was_sent_is_what_opens(self):
        quote = self.quote()
        before = self.get("quote_file", quote.pk)
        self.assertEqual(before["Content-Type"], "application/pdf")
        quote = mark_sent(quote)
        CrmSettings.objects.update_or_create(pk=1, defaults={"name": "Another name"})
        self.assertEqual(self.get("quote_file", quote.pk).content, bytes(quote.pdf))
        self.assertNotEqual(quote_pdf(quote), bytes(quote.pdf))

    @override_settings(CRM_CURRENCY="GBP")  # A4, and in the plain font
    def test_many_lines_go_on_over_the_page(self):
        quote = self.quote(*(line(text=f"Row {n}") for n in range(90)))
        text = self.text(quote)
        self.assertIn("Row 89", text)
        self.assertGreater(quote_pdf(quote, plain=True).count(b"/Type /Page\n"), 1)


class SettingsTests(QuoteCase):
    def save_settings(self, **data):
        base = {
            "name": "Us",
            "payment_terms_days": 14,
            "quote_valid_days": 7,
            "bill_time_from": "2026-01-01",
        }
        return self.post("settings", data=base | data)

    def upload(self, content, name="logo.png"):
        return self.save_settings(new_logo=SimpleUploadedFile(name, content))

    def test_only_the_consultancys_admins(self):
        rate = TaxRate.objects.create(name="VAT", percent=20)
        item = CatalogItem.objects.create(name="Hour", unit_price=100)
        urls = [reverse(f"crm:{name}") for name in ("settings", "catalog", "catalog_create")]
        urls += [reverse("crm:tax_rate_edit", args=[rate.pk])]
        urls += [reverse("crm:catalog_edit", args=[item.pk])]
        for person, status in ((self.agent, 403), (self.admin_b, 403), (self.admin_a, 200)):
            self.client.force_login(person)
            for url in urls:
                with self.subTest(person=person.username, url=url):
                    self.assertEqual(self.client.get(url).status_code, status)

    def test_a_logo_is_drawn_again_and_ends_up_on_the_pdf(self):
        plain = quote_pdf(self.quote())
        hidden = picture((2000, 1000), "JPEG") + b"<script>alert(1)</script>"
        self.assertEqual(self.upload(hidden, "x.html").status_code, 302)
        served = self.get("settings_logo")
        self.assertEqual(served["Content-Type"], "image/png")
        self.assertNotIn(b"script", served.content)
        self.assertEqual(Image.open(io.BytesIO(served.content)).size, (600, 300))
        self.assertIn(b"/Image", quote_pdf(self.quote()))
        self.assertNotIn(b"/Subtype /Image", plain)
        self.save_settings()
        self.assertEqual(self.get("settings_logo").status_code, 200)
        self.save_settings(remove_logo="on")
        self.assertEqual(self.get("settings_logo").status_code, 404)

    def test_what_is_not_a_logo_is_refused(self):
        svg = b'<svg xmlns="http://www.w3.org/2000/svg"/>'
        whole = picture((400, 400))
        for wrong in (svg, b"x", whole[:80], picture(kind="GIF"), picture((6000, 5000))):
            with self.subTest(size=len(wrong)):
                self.assertContains(self.upload(wrong), "field-error")
        self.assertEqual(bytes(CrmSettings.get_solo().logo), b"")

    def test_they_fill_in_new_quotes_and_companies(self):
        self.save_settings(default_terms="Net two weeks.")
        TaxRate.objects.create(name="Old", percent=5, is_default=True)
        TaxRate.objects.create(name="Sales tax", percent="6.250", is_default=True)
        self.assertEqual(TaxRate.objects.filter(is_default=True).count(), 1)
        page = self.get("quote_create", "beta")
        self.assertContains(page, "Net two weeks.")
        self.assertContains(page, 'data-tax="6.25"')
        week = (timezone.localdate() + timedelta(days=7)).isoformat()
        self.assertContains(page, f'value="{week}"')
        self.assertContains(self.get("company_create"), 'value="14"')

    def test_a_deleted_tax_rate_leaves_quotes_alone(self):
        rate = TaxRate.objects.create(name="VAT", percent=20)
        CatalogItem.objects.create(name="</script>Hour", unit_price=100, tax_rate=rate)
        quote = self.quote(line(tax="20"))
        page = self.get("quote_create", "beta")
        self.assertContains(page, "\\u003C/script\\u003EHour")
        self.post("tax_rate_edit", rate.pk, data={"delete": "1"})
        self.assertIsNone(CatalogItem.objects.get().tax_rate)
        self.assertEqual(Quote.objects.get(pk=quote.pk).tax_one_time, 20)
