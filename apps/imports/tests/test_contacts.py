import csv
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import CommandError, call_command
from django.test import TestCase

from apps.accounts.models import User
from apps.imports.models import ExternalRecord
from apps.tenancy.models import Organization


class ContactImportTests(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def csv_file(self, rows, fieldnames=("email", "first_name", "last_name", "phone")):
        path = Path(self.directory.name) / "contacts.csv"
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        return str(path)

    def run_import(self, path, **options):
        output = StringIO()
        call_command("import_contacts", csv=path, stdout=output, **options)
        return output.getvalue()

    def test_dry_run_changes_nothing(self):
        path = self.csv_file([{"email": "new@example.com", "first_name": "New"}])

        output = self.run_import(path, dry_run=True)

        self.assertFalse(User.objects.filter(email="new@example.com").exists())
        self.assertIn("created=1", output)

    def test_rerun_is_idempotent(self):
        path = self.csv_file([{"email": "same@example.com", "first_name": "Same"}])

        self.run_import(path)
        output = self.run_import(path)

        self.assertEqual(User.objects.filter(email="same@example.com").count(), 1)
        self.assertIn("skipped=1", output)

    def test_existing_agent_not_modified(self):
        agent = User.objects.create_user(
            username="agent",
            email="agent@example.com",
            role="agent",
            first_name="Original",
            last_name="Name",
            phone="123",
            department="Original department",
        )
        path = self.csv_file(
            [
                {
                    "email": agent.email,
                    "first_name": "Changed",
                    "last_name": "Changed",
                    "phone": "999",
                }
            ]
        )

        self.run_import(path, department="Changed department")

        agent.refresh_from_db()
        self.assertEqual(agent.role, "agent")
        self.assertEqual(agent.first_name, "Original")
        self.assertEqual(agent.last_name, "Name")
        self.assertEqual(agent.phone, "123")
        self.assertEqual(agent.department, "Original department")

    def test_bad_row_reported_not_raised(self):
        path = self.csv_file(
            [
                {"email": "", "first_name": "Missing"},
                {"email": "good@example.com", "first_name": "Good"},
            ]
        )

        output = self.run_import(path)

        self.assertTrue(User.objects.filter(email="good@example.com").exists())
        self.assertIn("errors=1", output)
        self.assertIn("row 2", output)

    def test_missing_required_header_refused(self):
        path = self.csv_file([{"first_name": "No email"}], fieldnames=("first_name", "last_name"))

        with self.assertRaisesMessage(CommandError, "email"):
            self.run_import(path)

    def test_existing_customer_blank_fields_are_filled(self):
        customer = User.objects.create_user(
            username="customer",
            email="customer@example.com",
            role="customer",
            first_name="Existing",
            last_name="",
            phone="",
            department="",
        )
        path = self.csv_file(
            [
                {
                    "email": customer.email,
                    "first_name": "Replacement",
                    "last_name": "New",
                    "phone": "555",
                }
            ]
        )

        self.run_import(path, department="New department")

        customer.refresh_from_db()
        self.assertEqual(customer.first_name, "Existing")
        self.assertEqual(customer.last_name, "New")
        self.assertEqual(customer.phone, "555")
        self.assertEqual(customer.department, "New department")

    def test_a_client_gets_their_own_contacts(self):
        beta = Organization.objects.create(name="Beta", slug="beta")
        path = self.csv_file([{"email": "ana@beta.example", "first_name": "Ana"}])
        self.run_import(path, organization="beta")
        self.assertEqual(User.objects.get(email="ana@beta.example").organization, beta)

        output = self.run_import(path)

        self.assertIn("errors=1", output)
        self.assertIn("another organization", output)
        with self.assertRaisesMessage(CommandError, "no organization gamma"):
            self.run_import(path, organization="gamma")

    def test_a_second_run_fills_in_more(self):
        self.run_import(self.csv_file([{"email": "same@example.com"}]))
        output = self.run_import(self.csv_file([{"email": "same@example.com", "phone": "555"}]))
        self.assertIn("updated=1", output)
        self.assertEqual(User.objects.get(email="same@example.com").phone, "555")

    def test_a_deleted_contact_comes_back(self):
        path = self.csv_file([{"email": "same@example.com"}])
        self.run_import(path)
        User.objects.get(email="same@example.com").delete()
        self.assertIn("created=1", self.run_import(path))
        user = User.objects.get(email="same@example.com")
        self.assertEqual(ExternalRecord.objects.get().object_id, user.pk)
