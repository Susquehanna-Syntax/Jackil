"""QuickBooks Online."""

from decimal import Decimal
from urllib.parse import quote

from decouple import config

from .client import Client, NotFound, Refused, as_sent, marker

MINOR_VERSION = "75"


def _quoted(text):
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _one_line(text):
    """A name as QuickBooks takes it: without colons, tabs and line ends."""
    return " ".join(text.replace(":", " ").split())


class QuickBooks(Client):
    provider, name = "qbo", "QuickBooks"
    authorize = "https://appcenter.intuit.com/connect/oauth2"
    token = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
    revoke = "https://developer.api.intuit.com/v2/oauth2/tokens/revoke"
    scope = "com.intuit.quickbooks.accounting"

    @staticmethod
    def sandbox():
        return config("QBO_SANDBOX", default=False, cast=bool)

    @property
    def in_us(self):
        return self.connection.country == "US"

    def go(self, method, path, *, key=None, body=None, **query):
        host = "sandbox-quickbooks" if self.sandbox() else "quickbooks"
        url = f"https://{host}.api.intuit.com/v3/company/{self.connection.remote_id}/{path}"
        query["minorversion"] = MINOR_VERSION
        if key:
            query["requestid"] = key
        return self.call(method, url, query=query, body=body)

    def reason(self, answer):
        error = answer.get("Fault") or answer["fault"]
        error = (error.get("Error") or error["error"])[0]
        text = error.get("Detail") or error.get("detail") or error.get("Message")
        return text, str(error.get("code")) == "610"

    def rows(self, kind, where=""):
        text = f"select * from {kind}{' where ' + where if where else ''} maxresults 1000"
        return self.go("GET", "query", query=text).get("QueryResponse", {}).get(kind, [])

    def read(self, kind, remote_id):
        return self.go("GET", f"{kind.lower()}/{quote(remote_id, safe='')}")[kind]

    # ---- the settings page

    def introduce(self):
        """Fill in which company this is. Returns the currency of its books."""
        info = self.go("GET", f"companyinfo/{self.connection.remote_id}")["CompanyInfo"]
        self.connection.name = str(info.get("CompanyName", ""))[:200]
        self.connection.country = str(info.get("Country", ""))[:10]
        prefs = self.rows("Preferences")[0]
        return prefs["CurrencyPrefs"]["HomeCurrency"]["value"]

    def choices(self):
        items = self.rows("Item", "Active = true")
        accounts = self.rows("Account", "Active = true")
        taxes = [] if self.in_us else self.rows("TaxCode", "Active = true")
        return {
            "items": [
                (row["Id"], row.get("FullyQualifiedName") or row["Name"])
                for row in items
                if row.get("Type") in ("Service", "NonInventory")
            ],
            "banks": [
                (row["Id"], row["Name"])
                for row in accounts
                if row.get("AccountType") in ("Bank", "Other Current Asset")
            ],
            # In the US there is nothing to choose: a line is taxed or not.
            "taxes": None if self.in_us else [(row["Id"], row["Name"], None) for row in taxes],
        }

    # ---- clients

    def _customer(self, company, profile):
        address = {
            "Line1": profile.address,
            "City": profile.city,
            "CountrySubDivisionCode": profile.region,
            "PostalCode": profile.postal_code,
            "Country": profile.country,
        }
        name = _one_line(company.name)
        body = {
            "DisplayName": name,
            "CompanyName": name[:100],
            "PrimaryEmailAddr": profile.billing_email and {"Address": profile.billing_email},
            "PrimaryPhone": profile.phone and {"FreeFormNumber": profile.phone[:30]},
            "BillAddr": {name: value for name, value in address.items() if value},
        }
        # What we do not know is left as it is over there.
        return {name: value for name, value in body.items() if value}

    def find_customer(self, company):
        name = _quoted(_one_line(company.name))
        found = self.rows("Customer", f"DisplayName = {name}")
        return found[0]["Id"] if found else ""

    def create_customer(self, company, profile, key):
        body = self._customer(company, profile)
        return self.go("POST", "customer", body=body, key=key)["Customer"]["Id"]

    def update_customer(self, remote_id, company, profile):
        there = self.read("Customer", remote_id)
        kept = {"Id": remote_id, "SyncToken": there["SyncToken"], "sparse": True}
        self.go("POST", "customer", body=self._customer(company, profile) | kept)

    # ---- invoices and credit notes

    @staticmethod
    def _kind(invoice):
        return "CreditMemo" if invoice.credit_of_id else "Invoice"

    def find_invoice(self, invoice):
        kind = self._kind(invoice)
        found = self.rows(kind, f"DocNumber = {_quoted(invoice.number)}")
        if not found:
            return ""
        if found[0].get("TxnDate") != invoice.issue_date.isoformat():
            raise Refused(f"There is another {invoice.number} in QuickBooks already.")
        return found[0]["Id"]

    def create_invoice(self, invoice, customer, key):
        body = {
            "DocNumber": invoice.number,
            "TxnDate": invoice.issue_date,
            "CustomerRef": {"value": customer},
            "Line": [self._line(line) for line in invoice.lines.select_related("quote_line")],
        }
        if not invoice.credit_of_id:
            body["DueDate"] = invoice.due_date
        if self.in_us:
            if invoice.tax:
                body["TxnTaxDetail"] = {"TotalTax": invoice.tax}
        else:
            body["GlobalTaxCalculation"] = "TaxExcluded"
        kind = self._kind(invoice)
        made = self.go("POST", kind.lower(), body=body, key=key)[kind]
        return made["Id"], Decimal(str(made["TotalAmt"]))

    def _line(self, line):
        text, quantity, price = as_sent(line)
        tax = ("TAX" if line.tax_rate else "NON") if self.in_us else self.tax_for(line.tax_rate)
        return {
            "DetailType": "SalesItemLineDetail",
            "Description": text[:4000],
            "Amount": line.net,
            "SalesItemLineDetail": {
                "ItemRef": {"value": self.item_for(line)},
                "Qty": quantity,
                "UnitPrice": price,
                "TaxCodeRef": {"value": tax},
            },
        }

    def void_invoice(self, remote_id):
        there = self.read("Invoice", remote_id)
        body = {"Id": remote_id, "SyncToken": there["SyncToken"]}
        self.go("POST", "invoice", body=body, operation="void")

    # ---- payments

    def send_payment(self, payment, invoice_id, credit_id, key):
        """``(remote id, note)``. A credit note is taken off an invoice with a
        payment of nothing that names both."""
        invoice, note = self.read("Invoice", invoice_id), marker(payment)
        customer, date = invoice["CustomerRef"]["value"], payment.date.isoformat()
        for there in self.rows(
            "Payment", f"CustomerRef = {_quoted(customer)} and TxnDate = {_quoted(date)}"
        ):
            if there.get("PrivateNote") == note:
                return there["Id"], ""
        linked = min(payment.amount, Decimal(str(invoice["Balance"])))
        if credit_id and not linked:
            return "", "The credit is on the client's account: the invoice was paid already."
        lines = [(linked, "Invoice", invoice_id)] if linked > 0 else []
        if credit_id:
            lines.append((linked, "CreditMemo", credit_id))
        body = {
            "CustomerRef": {"value": customer},
            "TotalAmt": 0 if credit_id else payment.amount,
            "TxnDate": payment.date,
            "PrivateNote": note,
            "Line": [
                {"Amount": amount, "LinkedTxn": [{"TxnId": remote_id, "TxnType": kind}]}
                for amount, kind, remote_id in lines
            ],
        }
        if payment.reference:
            body["PaymentRefNum"] = payment.reference[:21]
        if self.chosen("bank") and not credit_id:
            body["DepositToAccountRef"] = {"value": self.chosen("bank")}
        return self.go("POST", "payment", body=body, key=key)["Payment"]["Id"], ""

    def delete_payment(self, remote_id):
        try:
            there = self.read("Payment", remote_id)
        except NotFound:
            return
        body = {"Id": remote_id, "SyncToken": there["SyncToken"]}
        self.go("POST", "payment", body=body, operation="delete")
