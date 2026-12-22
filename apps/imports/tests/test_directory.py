import io
import json
import os
import urllib.error
from io import StringIO
from unittest.mock import patch

import ldap3
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase

from apps.accounts.models import User
from apps.imports.directories import DirectoryError, Person, entra, ldap
from apps.sla.management.commands import run_scheduler
from apps.tenancy.models import Organization


def person(name, role="customer", **extra):
    values = {"id": f"id-{name}", "email": f"{name}@x.com", "first_name": name.title()}
    return Person(role=role, **{**values, **extra})


class SyncTests(TestCase):
    source = "entra"

    def sync(self, *people, **options):
        out = StringIO()
        with patch("apps.imports.management.commands.sync_directory.client_for") as client:
            client.return_value.list_users.return_value = list(people)
            call_command("sync_directory", source=self.source, stdout=out, **options)
        return out.getvalue()

    def user(self, name):
        return User.objects.get(email=f"{name}@x.com")

    def test_sync_creates_and_updates_users(self):
        output = self.sync(person("ann", department="HR"), person("bob", role="agent"))
        self.assertIn("created=2", output)
        ann = self.user("ann")
        self.assertEqual((ann.first_name, ann.department, ann.role), ("Ann", "HR", "customer"))
        self.assertFalse(ann.has_usable_password())
        self.assertEqual(self.user("bob").role, "agent")

        output = self.sync(
            person("ann", email="ann.lee@x.com", department=""), person("bob", role="customer")
        )
        self.assertIn("updated=2", output)
        ann.refresh_from_db()
        self.assertEqual((ann.email, ann.department), ("ann.lee@x.com", "HR"))
        self.assertEqual(self.user("bob").role, "customer")
        self.assertEqual(User.objects.count(), 2)

    def test_somebody_with_an_account_keeps_it(self):
        agent = User.objects.create_user("old", "Ann@x.com", "p", role="agent")
        self.sync(person("ann"))
        agent.refresh_from_db()
        self.assertEqual((agent.first_name, agent.role), ("Ann", "agent"))
        self.assertTrue(agent.check_password("p"))
        self.assertEqual(User.objects.count(), 1)

    def test_only_its_own_accounts_get_a_new_address(self):
        User.objects.create_user("boss", "boss@x.com", "p", role="admin")
        self.sync(person("boss"))
        output = self.sync(person("boss", email="mine@x.com"))
        self.assertIn("change it here by hand", output)
        self.assertEqual(User.objects.get().email, "boss@x.com")

    def test_admin_not_downgraded(self):
        admin = User.objects.create_user("ann", "ann@x.com", "p", role="admin")
        self.sync(person("ann"), person("bob", role="admin"))
        self.sync(person("ann"), person("bob"))
        admin.refresh_from_db()
        self.assertEqual((admin.role, self.user("bob").role), ("admin", "admin"))

    def test_roles_stay_as_they_are_without_a_group_to_go_by(self):
        self.sync(person("ann", role=None))
        self.assertEqual(self.user("ann").role, "customer")
        User.objects.update(role="agent")
        self.sync(person("ann", role=None))
        self.assertEqual(self.user("ann").role, "agent")

    def test_missing_user_not_deactivated_without_flag(self):
        self.sync(person("ann"), person("bob"))
        self.sync(person("ann"))
        self.assertTrue(self.user("bob").is_active)

    def test_deactivate_missing_only_touches_synced_users(self):
        User.objects.create_user("hand", "hand@x.com", "p", role="agent")
        User.objects.create_user("cid", "cid@x.com", "p", role="agent")
        self.sync(person("ann"), person("bob"), person("cid"))
        output = self.sync(person("ann"), deactivate_missing=True)
        self.assertIn("deactivated=1", output)
        self.assertFalse(self.user("bob").is_active)
        for name in ("hand", "cid", "ann"):
            self.assertTrue(self.user(name).is_active, name)

    def test_who_comes_back_is_switched_on_again(self):
        self.sync(person("ann"), person("bob"))
        self.sync(person("ann"), deactivate_missing=True)
        User.objects.filter(email="ann@x.com").update(is_active=False)
        self.sync(person("ann"), person("bob"), deactivate_missing=True)
        self.assertTrue(self.user("bob").is_active)
        self.assertFalse(self.user("ann").is_active, "switched off by hand")

    def test_a_listing_that_lost_most_people_changes_nothing(self):
        people = [person(f"p{n}") for n in range(8)]
        self.sync(*people)
        for left in ([], [*people[:2], person("new")]):
            with self.assertRaises(CommandError):
                self.sync(*left, deactivate_missing=True)
        self.assertEqual(User.objects.filter(is_active=True).count(), 8)
        self.sync(*people[:2], deactivate_missing=True, allow_many=True)
        self.assertEqual(User.objects.filter(is_active=True).count(), 2)

    def test_the_last_admin_stays(self):
        self.sync(person("ann", role="admin"), person("bob"))
        output = self.sync(person("bob"), deactivate_missing=True)
        self.assertIn("last admin", output)
        self.assertTrue(self.user("ann").is_active)

    def test_dry_run_changes_nothing(self):
        self.assertIn("created=1", self.sync(person("ann"), dry_run=True))
        self.assertFalse(User.objects.exists())

    def test_rows_that_clash_are_reported(self):
        beta = Organization.objects.create(name="Beta", slug="beta")
        User.objects.create_user("eve", "eve@x.com", "p", role="customer", organization=beta)
        self.sync(person("ann"))
        output = self.sync(
            person("eve", role="admin"),
            person("twin", email="ann@x.com"),
            person("bad", email="nobody"),
            person("fine"),
        )
        self.assertIn("created=1 updated=0 skipped=0 errors=3", output)
        self.assertEqual(self.user("eve").role, "customer")

    def test_an_address_in_use_is_not_taken_over(self):
        self.sync(person("ann"), person("bob"))
        output = self.sync(person("ann", email="bob@x.com"), person("bob"))
        self.assertIn("belongs to bob", output)
        self.assertEqual(User.objects.filter(email="bob@x.com").count(), 1)

    def test_accounts_go_to_the_named_organization(self):
        beta = Organization.objects.create(name="Beta", slug="beta")
        self.sync(person("ann"), organization="beta")
        self.assertEqual(self.user("ann").organization, beta)


class LdapSyncTests(SyncTests):
    source = "ldap"


class SchedulerTests(SimpleTestCase):
    def test_scheduler_skips_when_interval_unset(self):
        with patch.dict(os.environ, {"DIRECTORY_SYNC_EVERY_MINUTES": ""}):
            self.assertNotIn("sync_directory", run_scheduler._senders())
        with patch.dict(os.environ, {"DIRECTORY_SYNC_EVERY_MINUTES": "30"}):
            self.assertEqual(run_scheduler._senders()["sync_directory"], 1800)


ENTRA = {
    "ENTRA_TENANT_ID": "t",
    "ENTRA_CLIENT_ID": "c",
    "ENTRA_CLIENT_SECRET": "hush",
    "ENTRA_AGENT_GROUP_ID": "agents",
    "ENTRA_ADMIN_GROUP_ID": "",
}


class EntraClientTests(SimpleTestCase):
    def setUp(self):
        for patcher in (
            patch.dict(os.environ, ENTRA),
            patch("apps.imports.directories.entra.time.sleep"),
            patch(
                "apps.imports.directories.entra.post_token",
                return_value=(200, {"access_token": "tok"}),
            ),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def list(self, *answers):
        """The people in Graph's *answers*, and the requests made for them."""

        def page(answer):
            return (
                answer if isinstance(answer, Exception) else io.BytesIO(json.dumps(answer).encode())
            )

        with patch("apps.imports.directories.entra.open_url") as self.opened:
            self.opened.side_effect = [page(answer) for answer in answers]
            return entra.Client().list_users()

    def busy(self, code=429):
        return urllib.error.HTTPError("u", code, "", {"Retry-After": "1"}, None)

    def test_every_page_is_read(self):
        more = f"{entra.GRAPH}/users?$skiptoken=2"
        ann = {"id": "1", "mail": "ann@x.com", "givenName": "Ann", "surname": None}
        people = self.list(
            {"value": [{"id": "2"}]},
            {"value": [ann, {"id": "3", "mail": None}], "@odata.nextLink": more},
            self.busy(),
            {"value": [{"id": "2", "mail": "bob@x.com"}]},
        )
        self.assertEqual(
            [(p.email, p.role) for p in people],
            [
                ("ann@x.com", "customer"),
                ("bob@x.com", "agent"),
            ],
        )
        self.assertEqual(self.opened.call_args.args[0].full_url, more)

    def test_half_an_answer_is_none(self):
        elsewhere = {"value": [], "@odata.nextLink": "https://evil.example/v1.0/users"}
        for answers in (
            [self.busy(403)],
            [{"value": []}, self.busy(500)],
            [{"value": []}, {}],
            [{"value": []}, elsewhere],
            [TimeoutError()],
        ):
            with self.assertRaises(DirectoryError) as caught:
                self.list(*answers)
            self.assertNotIn("hush", str(caught.exception))

    def test_credentials_are_needed(self):
        with patch.dict(os.environ, {"ENTRA_CLIENT_SECRET": ""}):
            with self.assertRaisesMessage(DirectoryError, "ENTRA_CLIENT_SECRET"):
                entra.Client()


LDAP = {
    "LDAP_URL": "ldaps://dc.example",
    "LDAP_BIND_DN": "cn=reader,dc=example",
    "LDAP_BIND_PASSWORD": "hush",
    "LDAP_BASE_DN": "ou=people,dc=example",
    "LDAP_AGENT_GROUP_DN": "CN=Agents,ou=groups,dc=example",
    "LDAP_ADMIN_GROUP_DN": "",
    "LDAP_STARTTLS": "",
    "LDAP_ALLOW_PLAINTEXT": "",
}


class LdapClientTests(SimpleTestCase):
    def setUp(self):
        patcher = patch.dict(os.environ, LDAP)
        patcher.start()
        self.addCleanup(patcher.stop)

    def list(self, *people, members=("cn=none,dc=example",)):
        server = ldap3.Server("fake", get_info=ldap3.NONE)
        fake = ldap3.Connection(
            server,
            LDAP["LDAP_BIND_DN"],
            "hush",
            client_strategy=ldap3.MOCK_SYNC,
            raise_exceptions=True,
            check_names=False,
        )
        add = fake.strategy.add_entry
        add(LDAP["LDAP_BIND_DN"], {"userPassword": "hush"})
        add("cn=agents,ou=groups,dc=example", {"objectClass": "group", "member": list(members)})
        for name, extra in people:
            values = {
                "objectClass": "person",
                "mail": f"{name}@x.com",
                "sn": name,
                "entryUUID": f"uuid-{name}",
            }
            add(f"cn={name},ou=people,dc=example", {**values, **extra})
        with patch.object(ldap.Client, "_connect", return_value=fake):
            return {found.email[:3]: found for found in ldap.Client().list_users()}

    def test_people_and_their_groups(self):
        found = self.list(
            ("ann", {"memberOf": "cn=Agents, ou=Groups, dc=example", "givenName": "Zoë"}),
            ("bob", {}),
            ("cid", {"entryUUID": "6a1f"}),
            members=["CN=Bob,ou=people,dc=example"],
        )
        roles = {name: each.role for name, each in found.items()}
        self.assertEqual(roles, {"ann": "agent", "bob": "agent", "cid": "customer"})
        self.assertEqual((found["ann"].first_name, found["ann"].last_name), ("Zoë", "ann"))
        self.assertEqual(found["cid"].id, "6a1f")

    def test_accounts_that_are_off_are_left_out(self):
        found = self.list(
            ("ann", {"userAccountControl": "514"}), ("bob", {"userAccountControl": "512"})
        )
        self.assertEqual(list(found), ["bob"])

    def test_a_name_is_not_an_id(self):
        with self.assertRaisesMessage(DirectoryError, "no objectGUID or entryUUID"):
            self.list(("ann", {"entryUUID": ""}))

    def test_a_group_that_is_not_there_stops_it(self):
        with patch.dict(os.environ, {"LDAP_AGENT_GROUP_DN": "cn=typo,dc=example"}):
            with self.assertRaises(DirectoryError):
                self.list(("ann", {}))

    def test_plaintext_url_refused_by_default(self):
        with patch.dict(os.environ, {"LDAP_URL": "ldap://dc.example"}):
            with self.assertRaisesMessage(DirectoryError, "not encrypted"):
                ldap.Client()
            with patch.dict(os.environ, {"LDAP_STARTTLS": "1"}):
                self.assertTrue(ldap.Client().start_tls)
            with patch.dict(os.environ, {"LDAP_ALLOW_PLAINTEXT": "1"}):
                with self.assertLogs("jackil.directory", "WARNING"):
                    self.assertFalse(ldap.Client().start_tls)

    def test_the_password_is_needed(self):
        # Servers take a name without one for an anonymous sign-in.
        with patch.dict(os.environ, {"LDAP_BIND_PASSWORD": ""}):
            with self.assertRaises(DirectoryError):
                ldap.Client()
