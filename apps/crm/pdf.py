"""Quotes and invoices as PDF files."""

import io
from pathlib import Path

from django.conf import settings
from django.utils import timezone
from django.utils.formats import date_format
from fpdf import FPDF, FontFace

from .models import CompanyProfile, CrmSettings
from .templatetags.crm_tags import money

FONTS = Path(__file__).parent / "fonts"
GREY, BLACK, RULE = (110, 107, 118), (28, 28, 34), (215, 213, 222)
LETTER = ("USD", "CAD")


class Sheet(FPDF):
    """Our letterhead. *plain* writes text a test can read back."""

    def __init__(self, name, when, *, plain=False):
        super().__init__(format="Letter" if settings.CRM_CURRENCY in LETTER else "A4")
        self.name, self.us = name, CrmSettings.get_solo()
        self.typeface = "Helvetica" if plain else "DM Sans"
        if plain:
            self.set_compression(False)
        else:
            self.add_font(self.typeface, "", FONTS / "DMSans-Regular.ttf")
            self.add_font(self.typeface, "B", FONTS / "DMSans-Bold.ttf")
        # The same document is the same bytes, whenever it is made.
        self.set_creation_date(when)
        self.set_title(name)
        self.set_margins(18, 18)
        self.set_auto_page_break(True, margin=22)
        self.add_page()

    def footer(self):
        self.set_y(-15)
        self.write_as(8, GREY)
        self.cell(0, 5, f"{self.name}   {self.page_no()} / {{nb}}", align="C")

    def write_as(self, size, color=BLACK, bold=False):
        self.set_font(self.typeface, "B" if bold else "", size)
        self.set_text_color(*color)

    def block(self, text, height=5, **options):
        """Text that wraps, with the next thing below it."""
        options = {"align": "L", "new_x": "LMARGIN", "new_y": "NEXT"} | options
        self.multi_cell(0, height, text, **options)

    def letterhead(self):
        top = self.get_y()
        if self.us.logo:
            box = {"w": 60, "h": 18, "keep_aspect_ratio": True}
            self.image(io.BytesIO(bytes(self.us.logo)), self.l_margin, top, **box)
        about = [self.us.address, self.us.email, self.us.phone]
        if self.us.tax_id:
            about.append(f"Tax ID {self.us.tax_id}")
        self.set_left_margin(self.w / 2)
        self.set_xy(self.w / 2, top)
        self.write_as(11, bold=True)
        self.block(self.us.name, align="R")
        self.write_as(9, GREY)
        self.block("\n".join(filter(None, about)), 4.5, align="R")
        self.set_left_margin(18)
        self.set_xy(18, max(self.get_y(), top + 20) + 8)

    def facts(self, rows):
        for label, value in rows:
            self.write_as(9, GREY)
            self.cell(32, 5.5, label)
            self.write_as(9)
            self.block(value, 5.5)

    def client(self, organization, contact):
        profile = CompanyProfile.of(organization)
        place = " ".join(filter(None, (profile.city, profile.region, profile.postal_code)))
        lines = [
            contact and contact.get_full_name(),
            profile.address,
            place,
            profile.country,
            profile.tax_id and f"Tax ID {profile.tax_id}",
        ]
        self.ln(5)
        self.write_as(9, GREY)
        self.block("For")
        self.write_as(11, bold=True)
        self.block(organization.name, 6)
        self.write_as(9)
        self.block("\n".join(filter(None, lines)))
        self.ln(5)

    def lines(self, heading, lines, subtotal, tax):
        self.ln(3)
        if heading:
            self.write_as(11, bold=True)
            self.block(heading, 7)
        self.write_as(9)
        self.set_draw_color(*RULE)
        with self.table(
            col_widths=(46, 10, 15, 9, 9, 17),
            text_align=("L", "R", "R", "R", "R", "R"),
            borders_layout="HORIZONTAL_LINES",
            line_height=5,
            padding=1.6,
            headings_style=FontFace(emphasis="BOLD", color=GREY),
        ) as table:
            table.row(("Description", "Qty", "Price", "Disc.", "Tax", "Amount"))
            for line in lines:
                table.row(
                    (
                        line.description,
                        f"{line.quantity.normalize():f}",
                        money(line.unit_price),
                        percent(line.discount),
                        percent(line.tax_rate),
                        money(line.net),
                    )
                )
        self.ln(2)
        for label, amount in (("Subtotal", subtotal), ("Tax", tax), ("Total", subtotal + tax)):
            last = label == "Total"
            self.write_as(10 if last else 9, bold=last)
            self.cell(self.epw - 40, 6, label, align="R")
            self.cell(40, 6, money(amount), align="R", new_x="LMARGIN", new_y="NEXT")

    def text_part(self, heading, text):
        if not text:
            return
        self.ln(5)
        if heading:
            self.write_as(11, bold=True)
            self.block(heading, 7)
        self.write_as(9)
        self.block(text)


def percent(value):
    return f"{value.normalize():f}%" if value else ""


def quote_pdf(quote, *, plain=False):
    """The PDF of *quote* as it is now."""
    sheet = Sheet(quote.name, quote.sent_at or quote.updated_at, plain=plain)
    sheet.letterhead()
    sheet.write_as(20, bold=True)
    sheet.block(quote.title, 9)
    sheet.ln(2)
    draft = " (draft)" if quote.status == quote.DRAFT else ""
    sheet.facts(
        [
            ("Quote", quote.name + draft),
            ("Date", date_format(timezone.localtime(quote.sent_at or quote.updated_at), "j F Y")),
            ("Valid until", date_format(quote.valid_until, "j F Y")),
        ]
    )
    sheet.client(quote.organization, quote.contact)
    sheet.text_part("", quote.intro)
    lines = list(quote.lines.all())
    for heading, when in (("One-time", "one_time"), ("Every month", "monthly")):
        chosen = [line for line in lines if line.recurring == (when == "monthly")]
        if chosen:
            subtotal = getattr(quote, f"subtotal_{when}")
            sheet.lines(heading, chosen, subtotal, getattr(quote, f"tax_{when}"))
    sheet.text_part("Terms", quote.terms)
    return bytes(sheet.output())


def invoice_pdf(invoice, *, plain=False):
    """The PDF of *invoice* as it is now."""
    when = invoice.sent_at or invoice.updated_at
    sheet = Sheet(invoice.name, when, plain=plain)
    sheet.letterhead()
    kind = "Credit note" if invoice.credit_of_id else "Invoice"
    sheet.write_as(20, bold=True)
    sheet.block(kind, 9)
    sheet.ln(2)
    facts = [
        ("Number", invoice.number or "Draft"),
        ("Date", date_format(invoice.issue_date or timezone.localdate(when), "j F Y")),
    ]
    if invoice.credit_of_id:
        facts.append(("For invoice", invoice.credit_of.name))
    elif invoice.due_date:
        facts.append(("Due", date_format(invoice.due_date, "j F Y")))
    sheet.facts(facts)
    sheet.client(invoice.organization, invoice.contact)
    sheet.lines("", list(invoice.lines.all()), invoice.subtotal, invoice.tax)
    sheet.text_part("Notes", invoice.notes)
    if not invoice.credit_of_id:
        sheet.text_part("How to pay", sheet.us.payment_details)
    return bytes(sheet.output())
