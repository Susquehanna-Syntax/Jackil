import csv
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import CommandError, call_command
from django.test import TestCase

from apps.accounts.models import Department, User
from apps.items.models import Item, ItemKind
from apps.tenancy.models import Organization


class ItemImportTests(TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.kind = ItemKind.objects.get(slug="server")
        self.owner = User.objects.create_user(
            username="owner", email="owner@example.com", role="agent"
        )
        self.department = Department.objects.create(name="IT")

    def csv_file(self, rows, fieldnames=None):
        path = Path(self.directory.name) / "items.csv"
        fields = fieldnames or (
            "name",
            "owner_email",
            "department",
            "vendor",
            "warranty_end",
            "notes",
        )
        with path.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        return str(path)

    def run_import(self, path, **options):
        output = StringIO()
        call_command("import_items", csv=path, kind=self.kind.slug, stdout=output, **options)
        return output.getvalue()

    def test_dry_run_changes_nothing(self):
        path = self.csv_file([{"name": "Dry run server"}])

        output = self.run_import(path, dry_run=True)

        self.assertFalse(Item.objects.filter(name="Dry run server").exists())
        self.assertIn("created=1", output)

    def test_rerun_is_idempotent(self):
        path = self.csv_file([{"name": "Same server"}])

        self.run_import(path)
        output = self.run_import(path)

        self.assertEqual(Item.objects.filter(name="Same server").count(), 1)
        self.assertIn("skipped=1", output)

    def test_existing_agent_not_modified(self):
        path = self.csv_file([{"name": "Owned server", "owner_email": self.owner.email}])

        self.run_import(path)

        self.owner.refresh_from_db()
        self.assertEqual(self.owner.role, "agent")
        self.assertEqual(self.owner.first_name, "")
        self.assertEqual(Item.objects.get(name="Owned server").owner, self.owner)

    def test_bad_row_reported_not_raised(self):
        path = self.csv_file([{"name": ""}, {"name": "Good server", "vendor": "Acme"}])

        output = self.run_import(path)

        self.assertTrue(Item.objects.filter(name="Good server").exists())
        self.assertIn("errors=1", output)
        self.assertIn("row 2", output)

    def test_missing_required_header_refused(self):
        path = self.csv_file([{"vendor": "Acme"}], fieldnames=("vendor", "notes"))

        with self.assertRaisesMessage(CommandError, "name"):
            self.run_import(path)

    def test_owner_from_another_organization_is_rejected(self):
        other_org = Organization.objects.create(name="Other", slug="other", ticket_key_prefix="OTH")
        other_owner = User.objects.create_user(
            username="other-owner",
            email="other-owner@example.com",
            role="agent",
            organization=other_org,
        )
        path = self.csv_file([{"name": "Foreign owner", "owner_email": other_owner.email}])

        output = self.run_import(path)

        self.assertFalse(Item.objects.filter(name="Foreign owner").exists())
        self.assertIn("errors=1", output)

    def test_item_fields_and_relations_are_imported(self):
        path = self.csv_file(
            [
                {
                    "name": "Full server",
                    "owner_email": self.owner.email,
                    "department": self.department.name,
                    "vendor": "Acme",
                    "warranty_end": "2027-12-31",
                    "notes": "Rack B4",
                }
            ]
        )

        self.run_import(path)

        item = Item.objects.get(name="Full server")
        self.assertEqual(item.kind, self.kind)
        self.assertEqual(item.owner, self.owner)
        self.assertEqual(item.department, self.department)
        self.assertEqual(item.vendor, "Acme")
        self.assertEqual(item.warranty_end.isoformat(), "2027-12-31")
        self.assertEqual(item.notes, "Rack B4")

    def test_a_second_run_updates_but_empties_nothing(self):
        self.run_import(self.csv_file([{"name": "Box", "vendor": "Acme", "notes": "Rack B4"}]))
        output = self.run_import(self.csv_file([{"name": "Box", "vendor": "Apex"}]))
        self.assertIn("updated=1", output)
        item = Item.objects.get(name="Box")
        self.assertEqual((item.vendor, item.notes), ("Apex", "Rack B4"))

    def test_attributes_are_lines_or_json(self):
        rows = [
            {"name": "A", "attributes": "Serial: X1"},
            {"name": "B", "attributes": '{"Serial": "X2"}'},
            {"name": "C", "attributes": "[1]"},
        ]
        output = self.run_import(self.csv_file(rows, fieldnames=("name", "attributes")))
        self.assertIn("errors=1", output)
        found = Item.objects.order_by("name").values_list("attributes", flat=True)
        self.assertEqual(list(found), [{"Serial": "X1"}, {"Serial": "X2"}])
