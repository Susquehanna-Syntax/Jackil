"""One organization's configuration never touches another's (issue #16, phase 16.3)."""

from email.message import EmailMessage
from email.utils import make_msgid
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import Department, User
from apps.api.models import ApiKey, Webhook
from apps.automation.engine import run_rules
from apps.automation.models import AssignmentGroup, AutomationRule, Macro
from apps.customfields.models import CustomField, RequestForm
from apps.inbox.email_service import inbox_for, send_ticket_reply
from apps.inbox.ingest import ingest_email
from apps.inbox.models import Inbox
from apps.inbox.poller import give_up
from apps.notifications.models import Notification
from apps.portals.models import Portal
from apps.sla.models import BusinessSchedule, SLAPolicy
from apps.tenancy.models import Organization, OrganizationMembership
from apps.tickets.models import Ticket, TicketMessage
from apps.wiki.models import Page, Space

from .test_ticket_scoping import make_org


def mail(sender, to, subject="Help"):
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = sender, to, subject
    message["Message-ID"] = make_msgid()
    message.set_content("The printer is on fire.")
    return message.as_bytes()


class TwoOrganizations(TestCase):
    def setUp(self):
        patcher = patch("apps.licensing.service.has_feature", side_effect=lambda slug: True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.org_a = Organization.default()
        self.org_b = make_org("beta")
        self.admin_a = self.person("ada", "admin", self.org_a)
        self.admin_b = self.person("ben", "admin", self.org_b)
        self.inbox_a = Inbox.objects.create(
            name="A", email_address="help@a.com", organization=self.org_a, is_default=True
        )
        self.inbox_b = Inbox.objects.create(
            name="B", email_address="help@b.com", organization=self.org_b
        )

    def person(self, name, role, org):
        return User.objects.create_user(name, f"{name}@x.com", "pw", role=role, organization=org)

    def ticket(self, org, **extra):
        author = User.objects.filter(role="customer", organization=org).first()
        author = author or self.person(f"customer-{org.slug}", "customer", org)
        return Ticket.objects.create(
            title="T", description="D", created_by=author, organization=org, **extra
        )


class AutomationTests(TwoOrganizations):
    def rule(self, org, *actions):
        return AutomationRule.objects.create(
            name="R",
            organization=org,
            trigger="on_reply",
            actions=[{"type": kind, "value": value} for kind, value in actions],
        )

    def test_rule_in_other_org_does_not_run(self):
        self.rule(self.org_b, ("set_priority", "critical"))
        ours, theirs = self.ticket(self.org_a), self.ticket(self.org_b)
        self.assertEqual((run_rules(ours, "on_reply"), run_rules(theirs, "on_reply")), (0, 1))
        self.assertEqual((ours.priority, theirs.priority), ("medium", "critical"))

    def test_a_rule_assigns_only_the_organizations_staff(self):
        ticket = self.ticket(self.org_a)
        self.rule(self.org_a, ("assign", self.admin_b.pk))
        run_rules(ticket, "on_reply")
        self.assertIsNone(ticket.assigned_to)

        group = AssignmentGroup.objects.create(name="G", organization=self.org_a)
        group.members.add(self.admin_b)
        self.rule(self.org_a, ("assign_group", group.pk))
        run_rules(ticket, "on_reply")
        self.assertIsNone(ticket.assigned_to)
        # A membership makes them one of its staff.
        OrganizationMembership.objects.create(user=self.admin_b, organization=self.org_a)
        run_rules(ticket, "on_reply")
        self.assertEqual(ticket.assigned_to, self.admin_b)


class MailTests(TwoOrganizations):
    def test_inbox_routes_to_its_org(self):
        ticket = ingest_email(mail("new@c.com", "help@b.com"), self.inbox_b)["ticket"]
        self.assertEqual(ticket.organization, self.org_b)
        # Or they could not open their own ticket.
        self.assertEqual(ticket.created_by.organization, self.org_b)

    def test_the_sender_does_not_choose_the_organization(self):
        self.person("cora", "customer", self.org_a)
        ticket = ingest_email(mail("cora@x.com", "help@b.com"), self.inbox_b)["ticket"]
        self.assertEqual(ticket.organization, self.org_b)

    def test_a_number_names_only_tickets_of_the_inboxes_organization(self):
        ticket = self.ticket(self.org_a, requester_email="me@c.com")
        for subject in (f"[{ticket.key}] hi", f"[#{ticket.pk}] hi"):
            with self.subTest(subject=subject):
                there = ingest_email(mail("me@c.com", "help@b.com", subject), self.inbox_b)
                self.assertEqual(there["status"], "created")
                here = ingest_email(mail("me@c.com", "help@a.com", subject), self.inbox_a)
                self.assertEqual(here["ticket"], ticket)

    def test_a_ticket_only_adopts_an_inbox_of_its_organization(self):
        ticket = self.ticket(self.org_a, requester_email="me@c.com")
        to = f"help+t-{ticket.reply_token}@b.com"
        self.assertEqual(ingest_email(mail("me@c.com", to), self.inbox_b)["ticket"], ticket)
        ticket.refresh_from_db()
        self.assertIsNone(ticket.inbox)
        ingest_email(mail("me@c.com", to, "Again"), self.inbox_a)
        ticket.refresh_from_db()
        self.assertEqual(ticket.inbox, self.inbox_a)

    def test_replies_never_leave_from_another_organizations_inbox(self):
        org_c = make_org("gamma")
        self.assertEqual(inbox_for(self.ticket(self.org_b)), self.inbox_b)
        self.assertEqual(inbox_for(self.ticket(self.org_b, inbox=self.inbox_a)), self.inbox_b)
        reply = TicketMessage.objects.create(ticket=self.ticket(org_c), kind="reply", body="Hi")
        self.assertFalse(send_ticket_reply(reply))

    def test_staff_of_another_organization_are_customers_here(self):
        ticket = self.ticket(self.org_a)
        to = f"help+t-{ticket.reply_token}@a.com"
        said = ingest_email(mail("ben@x.com", to), self.inbox_a)["message"]
        self.assertEqual((said.kind, said.is_public), ("incoming_email", True))
        said = ingest_email(mail("ada@x.com", to), self.inbox_a)["message"]
        self.assertEqual((said.kind, said.is_public), ("note", False))

    def test_an_assignee_who_left_the_organization_gets_nothing(self):
        self.inbox_b.default_assignee = self.admin_a
        self.inbox_b.save()
        ticket = ingest_email(mail("new@c.com", "help@b.com"), self.inbox_b)["ticket"]
        self.assertIsNone(ticket.assigned_to)

    def test_only_its_own_admins_hear_of_mail_that_failed(self):
        give_up(self.inbox_b, b"raw", ValueError())
        self.assertEqual([n.recipient for n in Notification.objects.all()], [self.admin_b])


class ConsoleTests(TwoOrganizations):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin_a)
        b = {"organization": self.org_b}
        self.desk_b = Department.objects.create(name="Desk", **b)
        self.field_b = CustomField.objects.create(label="Foreign field", **b)
        self.policy_b = SLAPolicy.objects.create(name="Foreign policy", **b)
        self.space_b = Space.objects.create(name="Foreign space", **b)
        self.portal_b = Portal.objects.create(
            name="Foreign portal", slug="foreign", is_published=True, is_default=True, **b
        )
        self.form_b = RequestForm.objects.create(name="Foreign form", **b)
        self.rows = {
            "inbox": self.inbox_b,
            "group": AssignmentGroup.objects.create(name="Foreign group", **b),
            "macro": Macro.objects.create(name="Foreign macro", body="x", **b),
            "rule": AutomationRule.objects.create(name="Foreign rule", **b),
            "webhook": Webhook.objects.create(name="Foreign hook", url="https://x.com", **b),
            "field": self.field_b,
            "reqform": self.form_b,
            "sla_policy": self.policy_b,
            "portal": self.portal_b,
        }
        self.key_b = ApiKey.objects.create(name="Foreign key", user=self.admin_b, **b)

    def test_console_lists_only_current_org(self):
        Inbox.objects.filter(pk=self.inbox_b.pk).update(name="Foreign inbox")
        for name in (
            "settings_home",
            "inbox_list",
            "sla_policy_list",
            "automation_home",
            "api_home",
            "field_list",
            "portal_list",
            "rule_create",
            "group_create",
            "reqform_create",
            "portal_create",
            "inbox_create",
            "sla_policy_create",
        ):
            with self.subTest(page=name):
                page = self.client.get(reverse(f"console:{name}"))
                self.assertEqual(page.status_code, 200)
                self.assertNotContains(page, "Foreign")
                self.assertNotContains(page, "help@b.com")

    def test_a_row_of_another_org_cannot_be_opened_changed_or_deleted(self):
        for kind, row in self.rows.items():
            for action in ("edit", "delete"):
                if (kind, action) == ("group", "delete"):
                    continue  # there is no such page
                with self.subTest(page=f"{kind}_{action}"):
                    url = reverse(f"console:{kind}_{action}", args=[row.pk])
                    self.assertNotEqual(self.client.post(url, {"name": "Taken"}).status_code, 200)
                    if action == "edit":
                        self.assertEqual(self.client.get(url).status_code, 404)
                    row.refresh_from_db()
                    self.assertNotEqual(getattr(row, "name", ""), "Taken")
        secret = self.rows["webhook"].secret
        for name, row in (
            ("webhook_rotate_secret", self.rows["webhook"]),
            ("sla_policy_targets", self.policy_b),
            ("portal_publish", self.portal_b),
            ("portal_make_default", self.portal_b),
        ):
            with self.subTest(page=name):
                url = reverse(f"console:{name}", args=[row.pk])
                self.assertEqual(self.client.post(url).status_code, 404)
        self.client.post(reverse("console:key_delete", args=[self.key_b.pk]))
        self.assertTrue(ApiKey.objects.filter(pk=self.key_b.pk).exists())
        self.assertEqual(Webhook.objects.get(pk=self.rows["webhook"].pk).secret, secret)

    def test_rows_of_another_org_cannot_be_chosen(self):
        refused = {
            "inbox_create": {
                "name": "N",
                "email_address": "n@a.com",
                "smtp_port": 587,
                "imap_port": 993,
                "imap_folder": "INBOX",
                "default_department": self.desk_b.pk,
            },
            "sla_policy_create": {
                "name": "N",
                "active": "on",
                "warn_at_percent": 75,
                "department": self.desk_b.pk,
            },
            "reqform_create": {"name": "N", "order": 0, "department": self.desk_b.pk},
            "group_create": {
                "name": "N",
                "strategy": "round_robin",
                "members": [self.admin_b.pk],
            },
            "portal_create": {
                "name": "N",
                "slug": "n",
                "accent": "sky",
                "spaces": [self.space_b.pk],
            },
        }
        for name, body in refused.items():
            with self.subTest(page=name):
                page = self.client.post(reverse(f"console:{name}"), body)
                self.assertEqual(page.status_code, 200)
                self.assertTrue(page.context["form"].errors)
        # Without the foreign choice each is accepted: that alone was refused.
        foreign = ("default_department", "department", "members", "spaces")
        for name, body in refused.items():
            with self.subTest(page=name, choice="none"):
                body = {k: v for k, v in body.items() if k not in foreign}
                page = self.client.post(reverse(f"console:{name}"), body)
                self.assertEqual(page.status_code, 302)

        body = {"name": "Fields", "order": 0, "form_fields": [self.field_b.pk]}
        self.client.post(reverse("console:reqform_create"), body)
        self.assertEqual(RequestForm.objects.get(name="Fields").fields.count(), 0)

    def test_new_rows_join_the_current_organization(self):
        self.client.force_login(self.admin_b)
        posts = {
            "macro_create": (Macro, {"name": "New", "body": "x"}),
            "rule_create": (AutomationRule, {"name": "New"}),
            "group_create": (AssignmentGroup, {"name": "New", "strategy": "round_robin"}),
            "sla_policy_create": (SLAPolicy, {"name": "New", "warn_at_percent": 75}),
            "key_create": (ApiKey, {"name": "New"}),
            "reqform_create": (RequestForm, {"name": "New", "order": 0}),
            "webhook_create": (
                Webhook,
                {"name": "New", "url": "https://x.com", "events": "ticket.created"},
            ),
        }
        for name, (model, body) in posts.items():
            with self.subTest(page=name):
                self.client.post(reverse(f"console:{name}"), body)
                self.assertEqual(model.objects.get(name="New").organization, self.org_b)
        self.client.post(reverse("console:sla_settings"), {"mode": "business"})
        self.assertEqual(BusinessSchedule.active(self.org_b).mode, "business")
        self.assertEqual(BusinessSchedule.active(self.org_a).mode, "24_7")

    def test_each_organization_has_its_own_defaults(self):
        self.assertTrue(Portal.objects.get(slug="help").is_default)
        body = {
            "name": "B",
            "email_address": "help@b.com",
            "smtp_port": 587,
            "imap_port": 993,
            "imap_folder": "INBOX",
            "is_default": "on",
        }
        self.client.force_login(self.admin_b)
        self.client.post(reverse("console:inbox_edit", args=[self.inbox_b.pk]), body)
        self.assertEqual(Inbox.objects.filter(is_default=True).count(), 2)

    def test_duplicate_department_name_allowed_across_orgs(self):
        Department.objects.create(name="Desk")
        self.assertEqual(Department.objects.filter(name="Desk").count(), 2)


class CustomerPagesTests(TwoOrganizations):
    def setUp(self):
        super().setUp()
        self.customer = self.person("cid", "customer", self.org_a)
        self.client.force_login(self.customer)
        b = {"organization": self.org_b}
        self.form_b = RequestForm.objects.create(name="Foreign form", **b)
        self.portal_b = Portal.objects.create(name="B", slug="b", is_published=True, **b)
        space = Space.objects.create(name="Foreign space", **b)
        Page.objects.create(
            space=space, title="Foreign guide", body="x", is_published_to_help_center=True
        )

    def test_request_forms_of_another_org_are_not_offered(self):
        url = reverse("tickets:ticket_create")
        page = self.client.get(url, {"form": self.form_b.slug})
        self.assertIsNone(page.context["selected_form"])
        self.assertNotContains(page, "Foreign")

    def test_a_portal_of_another_org_is_404(self):
        for name in ("portals:portal", "portals:portal_search", "portals:portal_suggest"):
            with self.subTest(page=name):
                page = self.client.get(reverse(name, args=["b"]), {"q": "foreign"})
                self.assertEqual(page.status_code, 404)

    def test_a_portal_shows_only_its_organizations_guides_and_forms(self):
        found = self.client.get(reverse("portals:portal_suggest", args=["help"]), {"q": "foreign"})
        self.assertEqual(found.json(), {"guides": [], "forms": []})
        for name in ("portals:portal", "portals:portal_search"):
            with self.subTest(page=name):
                page = self.client.get(reverse(name, args=["help"]), {"q": "guide"})
                self.assertNotContains(page, "Foreign")

    def test_macros_of_another_org_are_not_offered(self):
        Macro.objects.create(name="Ours", body="x")
        Macro.objects.create(name="Theirs", body="x", organization=self.org_b)
        self.client.force_login(self.admin_a)
        found = self.client.get(reverse("tickets:macro_list")).json()["macros"]
        names = [macro["name"] for macro in found]
        self.assertIn("Ours", names)
        self.assertNotIn("Theirs", names)
