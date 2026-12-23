from django.core.exceptions import ValidationError
from django.test import TestCase

from apps.accounts.models import User
from apps.imports import directory_sync
from apps.imports.directories import Person
from apps.imports.models import ExternalRecord
from apps.tenancy.models import Organization


class DirectorySyncPersonPinnedTests(TestCase):
    def setUp(self):
        self.organization = Organization.default()
        self.source = "entra"

    def person(self, external_id, email, **changes):
        values = {
            "id": external_id,
            "email": email,
            "first_name": "",
            "last_name": "",
            "department": "",
            "role": None,
        }
        values.update(changes)
        return Person(**values)

    def records(self):
        return ExternalRecord.objects.filter(
            organization=self.organization, source=self.source, model="user"
        )

    def sync_person(self, person):
        return directory_sync._sync_person(person, self.records(), self.organization, self.source)

    def record(self, external_id):
        return self.records().get(external_id=external_id)

    def test_new_person_is_created_and_linked(self):
        result = self.sync_person(
            self.person(
                "new-person",
                " New@X.com ",
                first_name="New",
                last_name="Person",
                department="HR",
                role="agent",
            )
        )
        self.assertEqual(result, "created")
        user = User.objects.get(email="new@x.com")
        record = self.record("new-person")
        self.assertEqual(record.object_id, user.pk)
        self.assertTrue(record.created)
        self.assertFalse(record.deactivated)
        self.assertEqual(
            (user.first_name, user.last_name, user.department), ("New", "Person", "HR")
        )
        self.assertEqual(user.role, "agent")
        self.assertFalse(user.has_usable_password())

    def test_existing_person_is_linked_without_becoming_a_new_account(self):
        user = User.objects.create_user(
            "linked", "linked@x.com", "pw", role="agent", first_name="Linked"
        )
        result = self.sync_person(self.person("linked-id", "linked@x.com", first_name="Linked"))
        self.assertEqual(result, "skipped")
        record = self.record("linked-id")
        self.assertEqual(record.object_id, user.pk)
        self.assertFalse(record.created)
        self.assertEqual(User.objects.filter(email="linked@x.com").count(), 1)
        self.assertTrue(user.check_password("pw"))

    def test_changed_values_update_but_empty_values_do_not_erase_them(self):
        original = self.person(
            "changed", "changed@x.com", first_name="Before", department="HR", role="customer"
        )
        self.assertEqual(self.sync_person(original), "created")
        changed = self.person(
            "changed", "changed@x.com", first_name="After", department="", role="agent"
        )
        self.assertEqual(self.sync_person(changed), "updated")
        user = User.objects.get(email="changed@x.com")
        self.assertEqual(user.first_name, "After")
        self.assertEqual(user.department, "HR")
        self.assertEqual(user.role, "agent")

    def test_reactivated_record_and_account_are_switched_back_on(self):
        user = User.objects.create_user(
            "back", "back@x.com", "pw", role="customer", first_name="Back"
        )
        user.is_active = False
        user.save(update_fields=["is_active"])
        ExternalRecord.objects.create(
            organization=self.organization,
            source=self.source,
            external_id="back-id",
            model="user",
            object_id=user.pk,
            created=True,
            deactivated=True,
        )
        result = self.sync_person(self.person("back-id", "back@x.com", first_name="Back"))
        self.assertEqual(result, "updated")
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        self.assertFalse(self.record("back-id").deactivated)

    def test_missing_created_account_is_deactivated(self):
        gone = self.person("gone", "gone@x.com", first_name="Gone")
        staying = self.person("staying", "staying@x.com", first_name="Staying")
        self.sync_person(gone)
        self.sync_person(staying)
        report = directory_sync.sync(
            self.source, [staying], self.organization, deactivate_missing=True
        )
        self.assertEqual(report.deactivated, 1)
        self.assertFalse(User.objects.get(email="gone@x.com").is_active)
        self.assertTrue(self.record("gone").deactivated)

    def test_refusals_keep_their_exact_messages_and_check_order(self):
        with self.assertRaises(ValidationError) as ctx:
            self.sync_person(self.person("bad-email", "not-an-email"))
        self.assertEqual(ctx.exception.messages, ["Enter a valid email address."])

        holder = User.objects.create_user("holder", "twin@x.com", "pw")
        ExternalRecord.objects.create(
            organization=self.organization,
            source=self.source,
            external_id="other-id",
            model="user",
            object_id=holder.pk,
            created=False,
        )
        with self.assertRaises(ValueError) as ctx:
            self.sync_person(self.person("new-twin", "twin@x.com"))
        self.assertEqual(
            str(ctx.exception), "another account in the directory has the same address"
        )

        ann = User.objects.create_user("ann", "ann@x.com", "pw")
        User.objects.create_user("bob", "bob@x.com", "pw")
        ExternalRecord.objects.create(
            organization=self.organization,
            source=self.source,
            external_id="ann-id",
            model="user",
            object_id=ann.pk,
            created=True,
        )
        with self.assertRaises(ValueError) as ctx:
            self.sync_person(self.person("ann-id", "bob@x.com"))
        self.assertEqual(str(ctx.exception), "the address belongs to bob here")

        beta = Organization.objects.create(name="Beta", slug="beta-sync-pinned")
        foreign = User.objects.create_user("foreign", "foreign@x.com", "pw", organization=beta)
        ExternalRecord.objects.create(
            organization=self.organization,
            source=self.source,
            external_id="foreign-id",
            model="user",
            object_id=foreign.pk,
            created=True,
        )
        with self.assertRaises(ValueError) as ctx:
            self.sync_person(self.person("foreign-id", "foreign@x.com"))
        self.assertEqual(str(ctx.exception), "the account is in another organization")

    def test_non_created_account_cannot_change_its_address(self):
        user = User.objects.create_user("boss", "boss@x.com", "pw", role="admin")
        self.sync_person(self.person("boss-id", "boss@x.com", first_name="Boss"))
        with self.assertRaises(ValueError) as ctx:
            self.sync_person(self.person("boss-id", "mine@x.com", first_name="Boss"))
        self.assertEqual(
            str(ctx.exception), "the address of boss was changed; change it here by hand"
        )
        user.refresh_from_db()
        self.assertEqual(user.email, "boss@x.com")
