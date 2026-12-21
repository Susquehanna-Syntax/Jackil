from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.api.models import ApiKey, Webhook
from apps.inbox.models import Inbox


class ConsoleAccessTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("adm", "adm@x.com", "pass", role="admin")
        self.customer = User.objects.create_user("cust", "cust@x.com", "pass", role="customer")

    def test_admin_can_open_settings(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(reverse("console:settings_home")).status_code, 200)

    def test_customer_redirected_from_settings(self):
        self.client.force_login(self.customer)
        resp = self.client.get(reverse("console:settings_home"))
        self.assertEqual(resp.status_code, 302)

    def test_anonymous_redirected_to_login(self):
        resp = self.client.get(reverse("console:inbox_list"))
        self.assertEqual(resp.status_code, 302)


class InboxFormTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("adm", "adm@x.com", "pass", role="admin")
        self.client.force_login(self.admin)

    def test_create_inbox(self):
        resp = self.client.post(
            reverse("console:inbox_create"),
            {
                "name": "Support",
                "email_address": "s@x.com",
                "smtp_port": 587,
                "imap_port": 993,
                "imap_folder": "INBOX",
                "is_default": "on",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(Inbox.objects.filter(email_address="s@x.com", is_default=True).exists())

    def test_setting_default_clears_previous_default(self):
        first = Inbox.objects.create(name="A", email_address="a@x.com", is_default=True)
        self.client.post(
            reverse("console:inbox_create"),
            {
                "name": "B",
                "email_address": "b@x.com",
                "smtp_port": 587,
                "imap_port": 993,
                "imap_folder": "INBOX",
                "is_default": "on",
            },
        )
        first.refresh_from_db()
        self.assertFalse(first.is_default)
        self.assertTrue(Inbox.objects.get(email_address="b@x.com").is_default)

    def test_blank_password_keeps_stored_value(self):
        inbox = Inbox.objects.create(
            name="A", email_address="a@x.com", smtp_host="mail.x.com", smtp_password="secret"
        )
        self.client.post(
            reverse("console:inbox_edit", args=[inbox.pk]),
            {
                "name": "A",
                "email_address": "a@x.com",
                "smtp_host": "mail.x.com",
                "smtp_port": 587,
                "smtp_password": "",  # left blank
                "imap_port": 993,
                "imap_folder": "INBOX",
            },
        )
        inbox.refresh_from_db()
        self.assertEqual(inbox.smtp_password, "secret")


class WebhookFormTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("adm", "adm@x.com", "pass", role="admin")
        self.client.force_login(self.admin)

    def test_get_create_page(self):
        resp = self.client.get(reverse("console:webhook_create"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "New webhook")

    def test_post_create_page_saves_webhook(self):
        resp = self.client.post(
            reverse("console:webhook_create"),
            {
                "name": "Notify",
                "url": "https://example.com/hook",
                "event": "ticket.created",
                "is_active": "on",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(
            Webhook.objects.filter(name="Notify", url="https://example.com/hook").exists()
        )

    def test_get_edit_page(self):
        webhook = Webhook.objects.create(
            name="Notify", url="https://example.com/hook", event="ticket.updated"
        )
        resp = self.client.get(reverse("console:webhook_edit", args=[webhook.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Edit webhook")

    def test_post_edit_page_updates_webhook(self):
        webhook = Webhook.objects.create(name="Notify", url="https://example.com/hook")
        resp = self.client.post(
            reverse("console:webhook_edit", args=[webhook.pk]),
            {
                "name": "Renamed",
                "url": "https://example.com/other",
                "event": "ticket.updated",
            },
        )
        self.assertEqual(resp.status_code, 302)
        webhook.refresh_from_db()
        self.assertEqual(webhook.name, "Renamed")
        self.assertFalse(webhook.is_active)


class SlaScheduleTimezoneTests(TestCase):
    """The business-hours window belongs to a zone the admin picks (issue #35)."""

    def setUp(self):
        from apps.sla.models import BusinessSchedule

        self.admin = User.objects.create_user("tzadm", "tz@x.com", "pass", role="admin")
        self.client.force_login(self.admin)
        self.schedule = BusinessSchedule.active() or BusinessSchedule.objects.create()

    def _post(self, zone):
        return self.client.post(
            reverse("console:sla_settings"),
            {
                "mode": "business",
                "workday_start": "09:00",
                "workday_end": "17:00",
                "timezone": zone,
            },
        )

    def test_page_offers_the_zone_picker(self):
        resp = self.client.get(reverse("console:sla_settings"))
        self.assertContains(resp, 'name="timezone"')
        self.assertContains(resp, '<option value="America/New_York"')

    def test_a_known_zone_is_saved(self):
        self._post("America/New_York")
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.timezone, "America/New_York")

    def test_an_unknown_zone_is_refused(self):
        before = self.schedule.timezone
        self._post("Mars/Olympus_Mons")
        self.schedule.refresh_from_db()
        self.assertEqual(self.schedule.timezone, before)


class TimerRuleFormTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("adm2", "adm2@x.com", "pass", role="admin")
        self.client.force_login(self.admin)

    def test_timer_rule_with_numeric_condition_and_repeat_is_saved(self):
        from apps.automation.models import AutomationRule

        page = self.client.get(reverse("console:rule_create"))
        self.assertContains(page, 'value="gte"')
        self.assertContains(page, 'name="repeat_every_hours"')
        self.client.post(
            reverse("console:rule_create"),
            {
                "name": "Pending reminder",
                "trigger": "on_timer",
                "is_active": "on",
                "order": "0",
                "cond_field": "hours_in_status",
                "cond_op": "gte",
                "cond_value": "48",
                "act_type": "add_note",
                "act_value": "still waiting",
                "repeat": "on",
                "repeat_every_hours": "24",
            },
        )
        rule = AutomationRule.objects.get(name="Pending reminder")
        self.assertEqual(
            rule.conditions, [{"field": "hours_in_status", "op": "gte", "value": "48"}]
        )
        self.assertTrue(rule.repeat)
        self.assertEqual(rule.repeat_every_hours, 24)

    def test_repeat_without_hours_is_saved_as_one_shot(self):
        from apps.automation.models import AutomationRule

        self.client.post(
            reverse("console:rule_create"),
            {"name": "Once", "trigger": "on_timer", "repeat": "on", "repeat_every_hours": ""},
        )
        rule = AutomationRule.objects.get(name="Once")
        self.assertFalse(rule.repeat)
        self.assertIsNone(rule.repeat_every_hours)


class AssignmentGroupFormTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("adm3", "adm3@x.com", "pass", role="admin")
        self.agent = User.objects.create_user("agt", "agt@x.com", "pass", role="agent")
        self.customer = User.objects.create_user("cust2", "cust2@x.com", "pass")
        self.client.force_login(self.admin)

    def test_group_form_offers_only_agents_and_admins(self):
        from apps.automation.models import AssignmentGroup

        page = self.client.get(reverse("console:group_create"))
        self.assertContains(page, self.agent.username)
        self.assertNotContains(page, self.customer.username)
        self.assertEqual(AssignmentGroup.objects.count(), 0)

    def test_create_group_with_members(self):
        from apps.automation.models import AssignmentGroup

        resp = self.client.post(
            reverse("console:group_create"),
            {"name": "Tier 1", "strategy": "least_loaded", "members": [self.agent.pk]},
        )
        self.assertEqual(resp.status_code, 302)
        group = AssignmentGroup.objects.get(name="Tier 1")
        self.assertEqual(group.strategy, "least_loaded")
        self.assertEqual(list(group.members.all()), [self.agent])
        home = self.client.get(reverse("console:automation_home"))
        self.assertContains(home, "Tier 1")

    def test_customer_cannot_open_group_form(self):
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse("console:group_create")).status_code, 302)

    def test_edit_group_keeps_members_no_longer_eligible(self):
        from apps.automation.models import AssignmentGroup

        retired = User.objects.create_user("ret", "ret@x.com", "pass", role="agent")
        group = AssignmentGroup.objects.create(name="T2", strategy="round_robin")
        group.members.set([self.agent, retired])
        retired.is_active = False
        retired.save(update_fields=["is_active"])
        # An unseen member would be dropped by the save below.
        page = self.client.get(reverse("console:group_edit", args=[group.pk]))
        member_choices = {str(pk) for pk, _ in page.context["form"].fields["members"].choices if pk}
        self.assertIn(str(retired.pk), member_choices)
        resp = self.client.post(
            reverse("console:group_edit", args=[group.pk]),
            {
                "name": "T2 renamed",
                "strategy": "round_robin",
                "members": [self.agent.pk, retired.pk],
            },
        )
        self.assertRedirects(resp, reverse("console:automation_home"))
        group.refresh_from_db()
        self.assertEqual(group.name, "T2 renamed")
        self.assertCountEqual(
            group.members.values_list("pk", flat=True), [self.agent.pk, retired.pk]
        )

    def test_a_member_of_two_groups_is_offered_once_and_rules_show_group_ids(self):
        from apps.automation.models import AssignmentGroup

        groups = [AssignmentGroup.objects.create(name=n) for n in ("One", "Two")]
        for group in groups:
            group.members.set([self.agent])
        page = self.client.get(reverse("console:group_edit", args=[groups[0].pk]))
        offered = [u.pk for u in page.context["form"].fields["members"].queryset]
        self.assertEqual(offered.count(self.agent.pk), 1)
        page = self.client.get(reverse("console:rule_create"))
        self.assertContains(page, f"{groups[1].pk} = Two")


class TemplateMoveTests(TestCase):
    """Inline scripts and handlers moved out (issue #28)."""

    def setUp(self):
        self.admin = User.objects.create_user("adm", "adm@x.com", "pass", role="admin")
        self.client.force_login(self.admin)

    def test_api_home_asks_before_revoking_a_key(self):
        ApiKey.objects.create(name="k", user=self.admin)
        resp = self.client.get(reverse("console:api_home"))
        self.assertContains(resp, 'data-confirm="Revoke this API key?"')
        self.assertNotContains(resp, "onsubmit")

    def test_rule_form_loads_its_script_file(self):
        resp = self.client.get(reverse("console:rule_create"))
        self.assertContains(resp, "js/console-rule-form.js")


class SLAPolicyConsoleTests(TestCase):
    def setUp(self):
        from apps.sla.models import SLAPolicy

        self.admin = User.objects.create_user("adm", "adm@x.com", "pass", role="admin")
        self.client.force_login(self.admin)
        self.default = SLAPolicy.objects.get(is_default=True)

    def _create_policy(self, name, **extra):
        data = {"name": name, "organization": "", "department": "", "active": "on"}
        data.update(extra)
        resp = self.client.post(reverse("console:sla_policy_create"), data)
        self.assertEqual(resp.status_code, 302)
        from apps.sla.models import SLAPolicy

        return SLAPolicy.objects.get(name=name)

    def test_policy_list_links_to_targets(self):
        body = self.client.get(reverse("console:sla_policy_list")).content.decode()
        self.assertIn("Default", body)
        self.assertIn(reverse("console:sla_policy_targets", args=[self.default.pk]), body)

    def test_create_policy_seeds_targets(self):
        from apps.sla.models import SLATarget

        policy = self._create_policy("Acme")
        self.assertEqual(
            SLATarget.objects.filter(policy=policy).count(),
            SLATarget.objects.filter(policy=self.default).count(),
        )

    def test_setting_default_clears_previous_default(self):
        from apps.sla.models import SLAPolicy

        policy = self._create_policy("Acme")
        resp = self.client.post(
            reverse("console:sla_policy_edit", args=[policy.pk]),
            {
                "name": "Acme",
                "organization": "",
                "department": "",
                "is_default": "on",
                "active": "on",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(SLAPolicy.objects.filter(is_default=True).count(), 1)
        policy.refresh_from_db()
        self.assertTrue(policy.is_default)
        self.default.refresh_from_db()
        self.assertFalse(self.default.is_default)

    def test_targets_page_edits_only_that_policy(self):
        from apps.sla.models import SLATarget

        policy = self._create_policy("Acme")
        resp = self.client.post(
            reverse("console:sla_policy_targets", args=[policy.pk]),
            {"response_high": 7, "resolution_high": 9, "mode": "24_7"},
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(SLATarget.objects.get(policy=policy, priority="high").response_minutes, 7)
        self.assertEqual(
            SLATarget.objects.get(policy=self.default, priority="high").response_minutes, 120
        )

    def test_creating_a_default_policy_seeds_from_previous_default(self):
        from apps.sla.models import SLATarget

        policy = self._create_policy("Acme", is_default="on")
        self.default.refresh_from_db()
        self.assertFalse(self.default.is_default)
        self.assertTrue(policy.is_default)
        # The new fallback starts with the same targets the old one had.
        self.assertEqual(
            SLATarget.objects.filter(policy=policy).count(),
            SLATarget.objects.filter(policy=self.default).count(),
        )

    def test_last_default_cannot_be_unset(self):
        from apps.sla.models import SLAPolicy

        resp = self.client.post(
            reverse("console:sla_policy_edit", args=[self.default.pk]),
            {"name": "Default", "organization": "", "department": "", "active": "on"},
        )
        self.assertEqual(resp.status_code, 200)
        self.default.refresh_from_db()
        self.assertTrue(self.default.is_default)
        self.assertEqual(SLAPolicy.objects.filter(is_default=True).count(), 1)

    def test_department_must_belong_to_selected_organization(self):
        from apps.accounts.models import Department
        from apps.sla.models import SLAPolicy
        from apps.tenancy.models import Organization

        alpha = Organization.objects.create(name="Alpha", slug="alpha", ticket_key_prefix="ALP")
        beta = Organization.objects.create(name="Beta", slug="beta", ticket_key_prefix="BET")
        dept = Department.objects.create(name="Beta Desk", organization=beta)
        resp = self.client.post(
            reverse("console:sla_policy_create"),
            {"name": "Mixed", "organization": alpha.pk, "department": dept.pk, "active": "on"},
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(SLAPolicy.objects.filter(name="Mixed").exists())

    def test_a_policy_can_be_deleted_but_not_the_default(self):
        from apps.sla.models import SLAPolicy

        policy = self._create_policy("Acme")
        for pk in (policy.pk, self.default.pk):
            self.client.post(reverse("console:sla_policy_delete", args=[pk]))
        self.assertEqual(list(SLAPolicy.objects.all()), [self.default])
