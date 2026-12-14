from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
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
