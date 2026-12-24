"""Xero."""

import base64
import json
from decimal import Decimal
from urllib.parse import quote

from .client import Client, NotFound, Refused, as_sent, marker

API = "https://api.xero.com/api.xro/2.0/"
GONE = ("DELETED", "VOIDED")


def _claims(token):
    """What an access token says. It came from Xero itself, so no check is needed."""
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


class Xero(Client):
    provider, name = "xero", "Xero"
    authorize = "https://login.xero.com/identity/connect/authorize"
    token = "https://identity.xero.com/connect/token"
    revoke = "https://identity.xero.com/connect/revocation"
    uses_pkce = True
    # Apps made since March 2026 only have these narrow ones.
    scope = (
        "offline_access accounting.contacts accounting.invoices accounting.payments "
        "accounting.settings.read"
    )

    def headers(self):
        tenant = self.connection.remote_id
        return {"xero-tenant-id": tenant} if tenant else {}

    def go(self, method, path, *, key=None, body=None, **query):
        return self.call(method, API + path, query=query, body=body, key=key)

    def reason(self, answer):
        for row in answer.get("Elements") or []:
            for error in row.get("ValidationErrors") or []:
                return error["Message"], False
        return answer.get("Message") or answer.get("Detail") or "", False

    # ---- the settings page

    def introduce(self):
        """Find out which organisation was picked. Returns the currency of its books."""
        event = _claims(self.connection.access_token).get("authentication_event_id")
        # Without this it lists the ones from earlier sign-ins as well.
        query = {"authEventId": event} if event else None
        answer = self.call("GET", "https://api.xero.com/connections", query=query)
        tenants = [row for row in answer["rows"] if row.get("tenantType") == "ORGANISATION"]
        if len(tenants) != 1:
            raise Refused("Pick exactly one organisation on Xero's page.")
        self.connection.remote_id = tenants[0]["tenantId"]
        own = self.go("GET", "Organisation")["Organisations"][0]
        self.connection.name = str(own.get("Name", ""))[:200]
        self.connection.country = str(own.get("CountryCode", ""))[:10]
        return own["BaseCurrency"]

    def choices(self):
        accounts = [
            row for row in self.go("GET", "Accounts")["Accounts"] if row.get("Status") == "ACTIVE"
        ]
        return {
            "items": [
                (row["Code"], f"{row['Code']} {row['Name']}")
                for row in accounts
                if row.get("Class") == "REVENUE" and row.get("Code")
            ],
            "banks": [
                (row["AccountID"], row["Name"])
                for row in accounts
                if row.get("Type") == "BANK" or row.get("EnablePaymentsToAccount")
            ],
            "taxes": [
                (row["TaxType"], row["Name"], row.get("EffectiveRate"))
                for row in self.go("GET", "TaxRates")["TaxRates"]
                if row.get("Status") == "ACTIVE" and row.get("CanApplyToRevenue")
            ],
        }

    # ---- clients

    def _contact(self, company, profile):
        address = {
            "AddressLine1": profile.address,
            "City": profile.city,
            "Region": profile.region,
            "PostalCode": profile.postal_code,
            "Country": profile.country[:50],
        }
        address = {name: value for name, value in address.items() if value}
        body = {
            "Name": company.name[:255],
            "EmailAddress": profile.billing_email,
            "TaxNumber": profile.tax_id,
            "Phones": profile.phone and [{"PhoneType": "DEFAULT", "PhoneNumber": profile.phone}],
            "Addresses": address and [{"AddressType": "POBOX", **address}],
        }
        # What we do not know is left as it is over there.
        return {name: value for name, value in body.items() if value}

    def find_customer(self, company):
        found = self.go("GET", "Contacts", searchTerm=company.name).get("Contacts", [])
        same = [row for row in found if row["Name"].casefold() == company.name.casefold()]
        return same[0]["ContactID"] if same else ""

    def create_customer(self, company, profile, key):
        body = {"Contacts": [self._contact(company, profile)]}
        return self.go("PUT", "Contacts", body=body, key=key)["Contacts"][0]["ContactID"]

    def update_customer(self, remote_id, company, profile):
        body = {"Contacts": [{"ContactID": remote_id, **self._contact(company, profile)}]}
        self.go("POST", "Contacts", body=body)

    # ---- invoices and credit notes

    def find_invoice(self, invoice):
        if invoice.credit_of_id:
            where = f'CreditNoteNumber=="{invoice.number}"'
            found = self.go("GET", "CreditNotes", where=where).get("CreditNotes", [])
        else:
            found = self.go("GET", "Invoices", InvoiceNumbers=invoice.number).get("Invoices", [])
        if not found:
            return ""
        there = found[0]
        same_day = there.get("DateString", "")[:10] == invoice.issue_date.isoformat()
        if there.get("Status") in GONE or not same_day:
            raise Refused(f"There is another {invoice.number} in Xero already.")
        return there.get("InvoiceID") or there["CreditNoteID"]

    def create_invoice(self, invoice, customer, key):
        body = {
            "Contact": {"ContactID": customer},
            "Date": invoice.issue_date,
            "LineAmountTypes": "Exclusive",
            "Status": "AUTHORISED",
            "LineItems": [self._line(line) for line in invoice.lines.select_related("quote_line")],
        }
        if invoice.credit_of_id:
            kind, name = "CreditNotes", "CreditNoteID"
            body |= {"Type": "ACCRECCREDIT", "CreditNoteNumber": invoice.number}
        else:
            kind, name = "Invoices", "InvoiceID"
            body |= {"Type": "ACCREC", "InvoiceNumber": invoice.number, "DueDate": invoice.due_date}
        made = self.go("PUT", kind, body={kind: [body]}, key=key)[kind][0]
        return made[name], Decimal(str(made["Total"]))

    def _line(self, line):
        text, quantity, price = as_sent(line)
        return {
            "Description": text[:4000],
            "Quantity": quantity,
            "UnitAmount": price,
            "AccountCode": self.item_for(line),
            "TaxType": self.tax_for(line.tax_rate),
            "TaxAmount": line.tax,
        }

    def _invoice(self, remote_id):
        return self.go("GET", f"Invoices/{quote(remote_id, safe='')}")["Invoices"][0]

    def void_invoice(self, remote_id):
        if self._invoice(remote_id).get("Status") in GONE:
            return
        body = {"InvoiceID": remote_id, "Status": "VOIDED"}
        self.go("POST", f"Invoices/{quote(remote_id, safe='')}", body=body)

    # ---- payments

    def send_payment(self, payment, invoice_id, credit_id, key):
        """``(remote id, note)``"""
        invoice, note = self._invoice(invoice_id), marker(payment)
        due = Decimal(str(invoice["AmountDue"]))
        if credit_id:
            return "", self._allocate(payment, invoice, due, credit_id, key)
        for row in invoice.get("Payments") or []:
            path = f"Payments/{quote(row['PaymentID'], safe='')}"
            there = self.go("GET", path)["Payments"][0]
            if there.get("Reference") == note and there.get("Status") not in GONE:
                return there["PaymentID"], ""
        if payment.amount > due:
            raise Refused(
                f"Only {due} is open on this invoice in Xero, and {payment.amount} was paid. "
                "Write this payment down in Xero yourself."
            )
        body = {
            "Invoice": {"InvoiceID": invoice_id},
            "Account": {"AccountID": self.chosen("bank")},
            "Date": payment.date,
            "Amount": payment.amount,
            "Reference": note,
        }
        made = self.go("PUT", "Payments", body={"Payments": [body]}, key=key)["Payments"][0]
        return made["PaymentID"], ""

    def _allocate(self, payment, invoice, due, credit_id, key):
        if any(row.get("CreditNoteID") == credit_id for row in invoice.get("CreditNotes") or []):
            return ""
        amount = min(payment.amount, due)
        if not amount:
            return "The credit is on the client's account: the invoice was paid already."
        row = {
            "Invoice": {"InvoiceID": invoice["InvoiceID"]},
            "Amount": amount,
            "Date": payment.date,
        }
        path = f"CreditNotes/{quote(credit_id, safe='')}/Allocations"
        self.go("PUT", path, body={"Allocations": [row]}, key=key)
        return ""

    def delete_payment(self, remote_id):
        path = f"Payments/{quote(remote_id, safe='')}"
        try:
            there = self.go("GET", path)["Payments"][0]
        except NotFound:
            return
        if there.get("Status") not in GONE:
            self.go("POST", path, body={"Status": "DELETED"})
