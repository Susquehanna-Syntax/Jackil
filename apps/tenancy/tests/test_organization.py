"""Organization model, the one-default rule, and the 16.1 backfill (issue #16)."""

from django.apps import apps as global_apps
from django.db import IntegrityError, connection, models, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase

from apps.tenancy.models import Organization

#: Every model that must live inside an organization (the issue #16 tenant list).
TENANT_MODELS = [
    ("tickets", "Ticket"),
    ("tickets", "TicketMessage"),
    ("tickets", "Attachment"),
    ("tickets", "TicketRating"),
    ("tickets", "SavedView"),
    ("automation", "AutomationRule"),
    ("automation", "Macro"),
    ("customfields", "CustomField"),
    ("customfields", "RequestForm"),
    ("portals", "Portal"),
    ("inbox", "Inbox"),
    ("sla", "SLATarget"),
    ("sla", "BusinessSchedule"),
    ("accounts", "Department"),
    ("api", "ApiKey"),
    ("api", "Webhook"),
    ("projects", "Project"),
    ("kb", "KBArticle"),
    ("wiki", "Space"),
    ("reports", "Report"),
    ("dashboards", "Dashboard"),
    ("items", "Item"),
    ("items", "ItemKind"),
]


#: The per-app migrations that add the nullable organization FK — the
#: state rows must be created in for the backfill to have work to do.
PRE_BACKFILL = [
    ("accounts", "0007_organization"),
    ("api", "0006_organization"),
    ("automation", "0003_organization"),
    ("customfields", "0003_organization"),
    ("dashboards", "0002_organization"),
    ("inbox", "0004_organization"),
    ("items", "0005_organization"),
    ("kb", "0003_organization"),
    ("portals", "0004_organization"),
    ("projects", "0002_organization"),
    ("reports", "0002_organization"),
    ("sla", "0005_organization"),
    ("tickets", "0015_organization"),
    ("wiki", "0005_organization"),
]


def _create_pre_org_rows(old_apps):
    """One row per tenant model at the state where ``organization`` is nullable.

    ``items`` and ``sla`` ship seed rows (one SLATarget per priority, six
    ItemKinds), so new rows there use names that cannot collide; the seeded
    rows are checked too by the no-NULL assertion in the test.
    """

    def get(app_label, model_name):
        return old_apps.get_model(app_label, model_name)

    rows = []

    def add(obj):
        rows.append((obj._meta.app_label, obj._meta.model_name, obj.pk))
        return obj

    user = get("accounts", "User").objects.create(username="backfill-agent")
    add(get("accounts", "Department").objects.create(name="Backfill Ops"))
    ticket = add(
        get("tickets", "Ticket").objects.create(
            title="Old ticket", description="From before organizations.", created_by=user
        )
    )
    add(get("tickets", "TicketMessage").objects.create(ticket=ticket, body="Old message"))
    add(
        get("tickets", "Attachment").objects.create(
            ticket=ticket, file="old.txt", original_name="old.txt"
        )
    )
    add(get("tickets", "TicketRating").objects.create(ticket=ticket, score=4))
    add(get("tickets", "SavedView").objects.create(name="Old view", owner=user))
    add(get("automation", "Macro").objects.create(name="Old macro", body="Hi there"))
    add(get("automation", "AutomationRule").objects.create(name="Old rule"))
    add(get("customfields", "CustomField").objects.create(label="Backfill field"))
    add(get("customfields", "RequestForm").objects.create(name="Backfill form"))
    add(get("portals", "Portal").objects.create(name="Backfill portal", slug="backfill-portal"))
    add(
        get("inbox", "Inbox").objects.create(
            name="Backfill inbox", email_address="backfill@example.com"
        )
    )
    add(get("sla", "BusinessSchedule").objects.create(name="Backfill schedule"))
    add(get("api", "ApiKey").objects.create(name="Backfill key", user=user))
    add(get("api", "Webhook").objects.create(name="Backfill hook", url="https://example.com/hook"))
    add(get("projects", "Project").objects.create(key="BACKFILL", name="Backfill project"))
    add(get("kb", "KBArticle").objects.create(title="Backfill article", body="Body"))
    add(get("wiki", "Space").objects.create(name="Backfill space"))
    add(get("reports", "Report").objects.create(name="Backfill report", owner=user))
    add(get("dashboards", "Dashboard").objects.create(name="Backfill dashboard", owner=user))
    item_kind = add(get("items", "ItemKind").objects.create(name="Backfill kind"))
    add(get("items", "Item").objects.create(name="Backfill item", kind=item_kind))
    return rows


class OrganizationTests(TestCase):
    def test_only_one_default_organization(self):
        org = Organization.default()
        self.assertTrue(org.is_default)
        # default() is get-or-create: a second call returns the same row.
        self.assertEqual(Organization.default().pk, org.pk)
        # The unique index is PARTIAL (condition=is_default), so a second
        # default is rejected while any number of non-default orgs coexist.
        Organization.objects.create(name="Acme", slug="acme", ticket_key_prefix="ACM")
        Organization.objects.create(name="Beta", slug="beta", ticket_key_prefix="BET")
        with transaction.atomic():
            with self.assertRaises(IntegrityError):
                Organization.objects.create(
                    name="Second", slug="second", ticket_key_prefix="SEC", is_default=True
                )
        self.assertEqual(Organization.objects.filter(is_default=True).count(), 1)
        self.assertEqual(Organization.objects.filter(is_default=False).count(), 2)


class TenantFieldTests(TestCase):
    def test_every_tenant_model_has_organization_field(self):
        for app_label, model_name in TENANT_MODELS:
            model = global_apps.get_model(app_label, model_name)
            with self.subTest(model=model_name):
                field = model._meta.get_field("organization")
                self.assertIsInstance(field, models.ForeignKey)
                self.assertIs(field.remote_field.model, Organization)
                # Sealed by the per-app non-null alters after the backfill.
                self.assertFalse(field.null)


class BackfillTests(TransactionTestCase):
    # Rewinding migrations runs SQLite DDL, which cannot happen inside a
    # TestCase's outer transaction. Tables are flushed between tests anyway.
    def setUp(self):
        executor = MigrationExecutor(connection)
        # Rewind to just after the nullable FKs exist, before the backfill:
        # migrating to an applied node unapplies its dependents, so naming
        # tenancy/0001 drops the backfill and naming each stage-1 FK drops
        # its stage-2 seal.
        executor.migrate([("tenancy", "0001_initial")] + PRE_BACKFILL)
        old_apps = executor.loader.project_state(PRE_BACKFILL).apps
        self.rows = _create_pre_org_rows(old_apps)
        # Fresh executor: the old one's loader still lists the rewound
        # migrations as applied. This re-runs tenancy/0002 and the seals.
        forward = MigrationExecutor(connection)
        forward.migrate(forward.loader.graph.leaf_nodes())

    def test_backfill_assigns_existing_rows(self):
        org = Organization.objects.get(is_default=True)
        self.assertEqual(org.slug, "default")
        for app_label, model_name, pk in self.rows:
            model = global_apps.get_model(app_label, model_name)
            with self.subTest(model=model_name):
                self.assertEqual(model._default_manager.get(pk=pk).organization_id, org.pk)
        # Nothing anywhere is left outside the default org — seed rows included.
        for app_label, model_name in TENANT_MODELS:
            model = global_apps.get_model(app_label, model_name)
            with self.subTest(model=model_name):
                self.assertFalse(model._default_manager.filter(organization__isnull=True).exists())
