"""The send_email and webhook actions, and the placeholders they use (#51)."""

import json
import urllib.error
from unittest.mock import patch

from django.core import mail
from django.db import transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Department, User
from apps.api.models import Webhook, WebhookDelivery
from apps.api.outbound import AddressRefused
from apps.api.webhooks import deliver, deliver_due
from apps.automation.engine import apply_actions, run_automation_timers, run_rules
from apps.automation.macros import PLACEHOLDERS, _placeholders, render_macro
from apps.automation.models import AutomationRule
from apps.inbox.email_service import process_due
from apps.inbox.models import Inbox, OutboundEmail
from apps.tenancy.models import Organization
from apps.tickets.models import Ticket

URL = "https://hooks.example/services/T0/s3cret"


class OutgoingCase(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            "sue", "sue@customer.example", "pw", first_name="Sue", last_name="Storm"
        )
        self.agent = User.objects.create_user(
            "ada", "ada@help.example", "pw", role="agent", first_name="Ada"
        )
        self.inbox = Inbox.objects.create(
            name="Support", email_address="support@help.example", is_default=True
        )
        self.ticket = Ticket.objects.create(
            title="Printer on fire", description="d", created_by=self.customer
        )

    def apply(self, *actions, actor=None):
        rule = AutomationRule.objects.create(name="Rule", actions=list(actions))
        return apply_actions(rule, self.ticket, actor=actor)

    def events(self):
        return list(self.ticket.messages.filter(kind="system").values_list("body", flat=True))


class PlaceholderTests(OutgoingCase):
    def test_known_names_are_filled_in(self):
        self.ticket.department = Department.objects.create(name="Ops")
        text = (
            "{{ticket.key}} {{ ticket.id }} {{ticket.title}} | {{requester.first_name}} "
            "{{requester.last_name}} {{requester.full_name}} {{requester.email}} | "
            "{{agent.first_name}} {{agent.full_name}} {{department.name}}"
        )
        self.assertEqual(
            render_macro(text, self.ticket, self.agent),
            (
                f"{self.ticket.display_key} {self.ticket.pk} Printer on fire | Sue Storm "
                "Sue Storm sue@customer.example | Ada Ada Ops",
                [],
            ),
        )

    def test_unknown_names_stay_and_are_reported_once(self):
        text = "{{ticket.reply_token}} {{ticket.reply_token}} {{settings.secret}} {% now 'Y' %}"
        self.assertEqual(
            render_macro(text, self.ticket, None), (text, ["ticket.reply_token", "settings.secret"])
        )

    def test_a_title_that_looks_like_a_placeholder_is_not_filled_in(self):
        self.ticket.title = "{{requester.email}}"
        self.assertEqual(
            render_macro("{{ticket.title}}", self.ticket, None)[0], "{{requester.email}}"
        )

    def test_the_form_lists_every_placeholder(self):
        self.assertEqual(tuple(_placeholders(self.ticket, self.agent)), PLACEHOLDERS)

    def test_nobody_there_renders_empty(self):
        self.ticket.created_by = self.ticket.department = None
        text = "[{{requester.full_name}}{{requester.email}}{{agent.full_name}}{{department.name}}]"
        self.assertEqual(render_macro(text, self.ticket, None), ("[]", []))
        self.ticket.requester_email = "bob@mail.example"
        self.assertEqual(
            render_macro("{{requester.email}}", self.ticket, None)[0], "bob@mail.example"
        )


class EmailActionTests(OutgoingCase):
    def email(self, to="requester", **value):
        value = {"to": to, "subject": "About {{ticket.key}}", "body": "Hi {{requester.first_name}}"}
        return {"type": "send_email", "value": value}

    def test_send_email_to_requester(self):
        self.assertEqual(self.apply(self.email()), ["send_email"])
        self.assertEqual(mail.outbox, [])
        self.assertEqual(self.events(), ["Automation emailed the requester"])
        process_due()
        sent = mail.outbox[0]
        self.assertEqual(sent.to, ["sue@customer.example"])
        self.assertEqual(sent.subject, f"About {self.ticket.display_key}")
        self.assertEqual(sent.body, "Hi Sue")
        self.assertEqual(sent.extra_headers["Auto-Submitted"], "auto-generated")
        self.assertIn(self.ticket.reply_token, sent.extra_headers["Reply-To"])
        self.assertEqual(self.ticket.messages.get(kind="system").email_status, "sent")

    def test_the_assignee_is_the_one_the_same_rule_picked(self):
        self.apply(self.email("assignee"), {"type": "assign", "value": str(self.agent.pk)})
        row = OutboundEmail.objects.exclude(subject__contains="You were assigned").get()
        self.assertEqual(row.to_addr, "ada@help.example")

    def test_send_email_to_an_address(self):
        self.apply(self.email("boss@help.example"))
        self.assertEqual(OutboundEmail.objects.get().to_addr, "boss@help.example")
        self.assertEqual(self.events(), ["Automation emailed boss@help.example"])

    def test_a_title_with_a_line_break_adds_no_header(self):
        self.ticket.title = "Hi\r\nBcc: all@help.example"
        value = {"to": "requester", "subject": "{{ticket.title}}", "body": "b"}
        self.apply({"type": "send_email", "value": value})
        self.assertEqual(OutboundEmail.objects.get().subject, "Hi Bcc: all@help.example")

    def test_an_email_that_cannot_go_says_so(self):
        self.agent.is_active = False
        self.agent.save()
        self.ticket.assigned_to = self.agent
        # Its own inbox would read the email back in as a reply.
        for to in ("assignee", "support+x@help.example"):
            self.assertEqual(self.apply(self.email(to)), [])
        for value in ("requester", None, {"to": "nobody", "subject": "s", "body": "b"}, {}):
            self.assertEqual(self.apply({"type": "send_email", "value": value}), [])
        value = {"to": "requester", "subject": " ", "body": "b"}
        self.assertEqual(self.apply({"type": "send_email", "value": value}), [])
        self.assertEqual(OutboundEmail.objects.count(), 0)
        self.assertEqual(len(self.events()), 7)
        self.assertTrue(all("email not sent: " in text for text in self.events()))

    def test_a_refused_email_shows_on_the_ticket(self):
        self.apply(self.email())
        OutboundEmail.objects.update(attempts=99)
        with patch("django.core.mail.EmailMultiAlternatives.send", side_effect=OSError("no")):
            process_due()
        self.client.force_login(self.agent)
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertContains(page, "Delivery failed")

    def test_the_customer_does_not_see_that_a_rule_ran(self):
        self.apply(self.email("boss@help.example"))
        self.client.force_login(self.customer)
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertNotContains(page, "boss@help.example")


@patch("apps.api.webhooks.open_url")
class WebhookActionTests(OutgoingCase):
    BODY = {"text": "{{ticket.key}}", "nested": [{"by": "{{requester.email}}"}, 3, None]}

    def webhook(self, **value):
        return {"type": "webhook", "value": {"url": URL, "body": self.BODY, **value}}

    def answer(self, open_url, status=200):
        open_url.return_value.__enter__.return_value.status = status

    def test_webhook_posts_json_from_the_queue(self, open_url):
        self.answer(open_url)
        self.assertEqual(self.apply(self.webhook()), ["webhook"])
        open_url.assert_not_called()
        self.assertEqual(self.events(), [])
        self.assertEqual(deliver_due(), (1, 0))
        request = open_url.call_args.args[0]
        self.assertEqual(request.full_url, URL)
        self.assertEqual(request.get_header("X-jackil-event"), "automation")
        self.assertIsNone(request.get_header("X-jackil-signature"))
        self.assertEqual(
            json.loads(request.data),
            {
                "text": self.ticket.display_key,
                "nested": [{"by": "sue@customer.example"}, 3, None],
            },
        )
        self.assertEqual(open_url.call_args.kwargs, {"allow_private": False})
        # The rest of the URL can be a secret.
        self.assertEqual(self.events(), ["Automation webhook to hooks.example returned 200"])

    def test_without_a_body_it_sends_the_ticket(self, open_url):
        self.apply(self.webhook(body={}))
        sent = json.loads(WebhookDelivery.objects.get().payload)
        self.assertEqual((sent["event"], sent["ticket"]["id"]), ("automation", self.ticket.pk))

    @override_settings(AUTOMATION_WEBHOOK_ALLOW_PRIVATE=True)
    def test_private_addresses_when_the_setting_is_on(self, open_url):
        self.answer(open_url)
        self.apply(self.webhook())
        deliver_due()
        self.assertEqual(open_url.call_args.kwargs, {"allow_private": True})

    def test_a_failure_is_noted_once_it_is_final(self, open_url):
        open_url.side_effect = urllib.error.HTTPError(URL, 500, "no", {}, None)
        self.apply(self.webhook())
        for _ in range(5):
            self.assertEqual(self.events(), [])
            WebhookDelivery.objects.update(next_attempt_at=timezone.now())
            deliver_due()
        self.assertEqual(self.events(), ["Automation webhook to hooks.example failed: http 500"])
        self.assertEqual(deliver_due(), (0, 0))

    def test_a_refused_address_is_named_on_the_ticket(self, open_url):
        open_url.side_effect = AddressRefused("refused: private address")
        self.apply(self.webhook())
        WebhookDelivery.objects.update(attempts=4)
        deliver_due()
        self.assertIn("refused: private address", self.events()[0])

    def test_malformed_webhooks_are_not_queued(self, open_url):
        for value in (
            URL,
            {},
            {"url": "file:///etc/passwd"},
            {"url": "ftp://hooks.example/"},
            {"url": "https://hooks.example/" + "x" * 500},
            {"url": None},
            {"url": URL, "body": "text"},
        ):
            with self.subTest(value=value):
                self.assertEqual(self.apply({"type": "webhook", "value": value}), [])
        self.assertFalse(WebhookDelivery.objects.exists())
        self.assertEqual(len(self.events()), 7)

    def test_a_deleted_ticket_does_not_stop_the_delivery(self, open_url):
        self.answer(open_url)
        self.apply(self.webhook())
        self.ticket.delete()
        self.assertEqual(deliver_due(), (1, 0))

    def test_nothing_is_sent_when_the_change_is_rolled_back(self, open_url):
        with transaction.atomic():
            self.apply(self.webhook())
            transaction.set_rollback(True)
        self.assertFalse(WebhookDelivery.objects.exists())

    def test_rules_and_timers_run_them(self, open_url):
        AutomationRule.objects.create(name="Reply", trigger="on_reply", actions=[self.webhook()])
        AutomationRule.objects.create(name="Timer", trigger="on_timer", actions=[self.webhook()])
        self.assertEqual(run_rules(self.ticket, "on_reply"), 1)
        self.assertEqual(run_automation_timers(), 1)
        self.assertEqual(run_automation_timers(), 0)
        self.assertEqual(WebhookDelivery.objects.count(), 2)


@patch("apps.api.webhooks.open_url")
class OrdinaryWebhookTests(TestCase):
    """Those of the settings page, which share the sender."""

    def allowed(self, open_url, organization):
        open_url.return_value.__enter__.return_value.status = 200
        hook = Webhook.objects.create(name="h", url="http://10.0.0.5/", organization=organization)
        ticket = Ticket.objects.create(title="T", description="d")
        deliver(
            WebhookDelivery.objects.create(
                webhook=hook, event="ticket.created", payload="{}", ticket_id=ticket.pk
            )
        )
        self.assertFalse(ticket.messages.exists())
        self.assertTrue(open_url.call_args.args[0].get_header("X-jackil-signature"))
        return open_url.call_args.kwargs["allow_private"]

    def test_only_the_default_organization_reaches_the_local_network(self, open_url):
        default = Organization.objects.get(is_default=True)
        self.assertTrue(self.allowed(open_url, default))
        other = Organization.objects.create(name="Beta", slug="beta")
        self.assertFalse(self.allowed(open_url, other))
        with override_settings(AUTOMATION_WEBHOOK_ALLOW_PRIVATE=True):
            self.assertTrue(self.allowed(open_url, other))


class RuleFormTests(TestCase):
    def setUp(self):
        self.client.force_login(User.objects.create_user("root", password="pw", role="admin"))

    def save(self, **rows):
        columns = {
            f"act_{name}": rows.get(name, [""] * len(rows["type"]))
            for name in ("type", "value", "to", "subject", "email_body", "url", "json")
        }
        data = {"name": "Rule", "trigger": "on_create", "is_active": "on", **columns}
        return self.client.post(reverse("console:rule_create"), data, follow=True)

    def test_each_row_keeps_its_own_fields(self):
        self.save(
            type=["add_note", "send_email", "webhook", "webhook"],
            value=["hello", "", "", ""],
            to=["", "requester", "", ""],
            subject=["", "S", "", ""],
            email_body=["", "Text", "", ""],
            url=["", "", URL, URL],
            json=["", "", '{"a": "é"}', ""],
        )
        rule = AutomationRule.objects.get(name="Rule")
        self.assertEqual(
            rule.actions,
            [
                {"type": "add_note", "value": "hello"},
                {
                    "type": "send_email",
                    "value": {"to": "requester", "subject": "S", "body": "Text"},
                },
                {"type": "webhook", "value": {"url": URL, "body": {"a": "é"}}},
                {"type": "webhook", "value": {"url": URL, "body": {}}},
            ],
        )
        page = self.client.get(reverse("console:rule_edit", args=[rule.pk])).content.decode()
        for text in ("hello", 'value="requester"', ">Text<", URL, "&quot;a&quot;: &quot;é&quot;"):
            self.assertIn(text, page)
        self.assertIn("{{ticket.key}}", page)

    def test_a_mistake_is_explained_and_nothing_typed_is_lost(self):
        for rows, words in (
            ({"type": ["webhook"], "url": [URL], "json": ["{oops"]}, "JSON body must be an object"),
            ({"type": ["webhook"], "url": [URL], "json": ["[1]"]}, "JSON body must be an object"),
            ({"type": ["webhook"], "url": ["gopher://x"]}, "must start with http"),
            ({"type": ["send_email"], "to": ["bob"], "subject": ["S"]}, "must be requester"),
        ):
            with self.subTest(rows=rows):
                page = self.save(**rows)
                self.assertContains(page, words)
                typed = rows.get("json") or rows.get("url") or rows["to"]
                self.assertContains(page, typed[0])
        self.assertFalse(AutomationRule.objects.filter(name="Rule").exists())

    def test_a_mistake_in_an_edit_leaves_the_rule_as_it_was(self):
        rule = AutomationRule.objects.create(name="Old", actions=[])
        data = {"name": "New", "act_type": "webhook", "act_url": "x"}
        self.client.post(reverse("console:rule_edit", args=[rule.pk]), data)
        rule.refresh_from_db()
        self.assertEqual((rule.name, rule.actions), ("Old", []))
