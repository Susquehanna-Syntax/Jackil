"""Customers an admin chose to approve tickets: what they can do, and no more."""

import tempfile
from unittest.mock import patch

from django.contrib.admin.models import LogEntry
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.automation.engine import run_rules
from apps.automation.models import AutomationRule
from apps.customfields.models import RequestForm
from apps.inbox.models import Inbox, OutboundEmail
from apps.tenancy.models import Organization
from apps.tickets.approvals import CannotDecide, approval_for, possible_approvers
from apps.tickets.models import Attachment, Ticket, TicketMessage

from .test_approvals import ApprovalCase


class CustomerApproverCase(ApprovalCase):
    def setUp(self):
        super().setUp()
        self.home = Organization.default()
        self.mia = self.person("mia", "customer", approves_in=self.home)
        self.other = self.person("other", "customer")
        self.url = reverse("tickets:ticket_detail", args=[self.ticket.pk])
        TicketMessage.objects.create(
            ticket=self.ticket, author=self.agent, kind="note", body="SECRET NOTE", is_public=False
        )
        TicketMessage.objects.create(
            ticket=self.ticket, author=self.agent, kind="reply", body="PUBLIC REPLY", is_public=True
        )

    def get(self, person, url=None):
        self.client.force_login(person)
        return self.client.get(url or self.url)

    def post(self, person, **data):
        self.client.force_login(person)
        response = self.client.post(self.url, data, follow=True)
        self.ticket.refresh_from_db()
        return response

    def can_open(self, person):
        return self.get(person).status_code == 200


class AnsweringTests(CustomerApproverCase):
    def test_only_chosen_customers_are_asked(self):
        self.assertEqual(self.ask(self.mia, self.other), [self.mia])
        self.assertEqual(self.states(), {"mia": "pending"})

    def test_they_read_it_without_the_internal_side_and_answer(self):
        self.ask(self.mia, self.ann)
        page = self.get(self.mia)
        self.assertContains(page, "PUBLIC REPLY")
        self.assertContains(page, 'value="approved"')
        for hidden in ("SECRET NOTE", "Approval requested", 'id="composer"', "manage_trigger"):
            self.assertNotContains(page, hidden)
        # Who else was asked is not their business.
        self.assertEqual([row.approver for row in page.context["approvals"]], [self.mia])
        page = self.post(self.mia, action="approve", decision="rejected", comment="Too dear")
        self.assertEqual((self.ticket.status, self.states()["mia"]), ("open", "rejected"))
        self.assertContains(page, "Too dear")
        self.assertNotContains(page, 'value="approved"')
        self.assertNotContains(self.get(self.customer), "Too dear")
        self.assertContains(self.get(self.agent), "Rejected by mia: Too dear")

    def test_the_ticket_is_closed_to_them_unless_asked(self):
        self.assertFalse(self.can_open(self.mia))
        self.ask(self.mia, self.ann)
        self.assertTrue(self.can_open(self.mia))
        self.assertFalse(self.can_open(self.other))
        # Somebody else was quicker.
        self.answer(self.ann, "approved")
        self.assertFalse(self.can_open(self.mia))

    def test_nothing_else_is_allowed(self):
        self.ask(self.mia)
        count = self.ticket.messages.count()
        self.post(self.mia, action="message", body="Hello", cc="x@y.example")
        self.post(self.mia, action="message", message_kind="note", body="Hello")
        self.post(self.mia, action="manage", status="closed", priority="critical")
        self.post(self.mia, action="request_approval", approvers=[self.ann.pk])
        self.assertEqual(self.ticket.messages.count(), count)
        self.assertEqual((self.ticket.status, self.ticket.cc), ("awaiting_approval", ""))
        self.assertEqual(self.states(), {"mia": "pending"})
        edit = reverse("tickets:ticket_edit", args=[self.ticket.pk])
        self.client.post(edit, {"title": "Mine", "description": "D"})
        rate = reverse("tickets:ticket_rate", args=[self.ticket.pk])
        self.client.post(rate, {"score": "1"})
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.title, "Laptop")
        self.assertFalse(hasattr(self.ticket, "rating") and self.ticket.rating)
        for name in ("tickets:user_search", "tickets:activity_log", "tickets:ticket_export"):
            answer = self.client.get(reverse(name))
            self.assertNotContains(answer, "Laptop", status_code=answer.status_code)

    def test_files_only_of_public_messages(self):
        self.ask(self.mia)
        self.enterContext(
            override_settings(MEDIA_ROOT=self.enterContext(tempfile.TemporaryDirectory()))
        )
        note = self.ticket.messages.get(kind="note")
        for message, status in ((None, 200), (note, 404)):
            file = Attachment.objects.create(
                ticket=self.ticket,
                message=message,
                file=SimpleUploadedFile("a.txt", b"x"),
                original_name="a.txt",
                size=1,
            )
            answer = self.get(self.mia, reverse("tickets:attachment_download", args=[file.pk]))
            self.assertEqual(answer.status_code, status)
            if status == 200:
                self.assertEqual(b"".join(answer.streaming_content), b"x")

    def test_nobody_approves_their_own_request(self):
        Ticket.objects.filter(pk=self.ticket.pk).update(created_by=self.mia)
        self.ticket.refresh_from_db()
        self.assertNotIn(self.mia, possible_approvers(self.ticket))
        self.assertEqual(self.ask(self.mia), [])

    def test_no_longer_chosen_or_moved_away(self):
        self.ask(self.mia)
        beta = Organization.objects.create(name="Beta", slug="beta", ticket_key_prefix="BET")
        for change in (
            {"approves_in": None},
            {"approves_in": beta},
            {"organization": beta},
            {"is_active": False},
        ):
            with self.subTest(change):
                kept = {name: getattr(self.mia, name) for name in change}
                User.objects.filter(pk=self.mia.pk).update(**change)
                mia = User.objects.get(pk=self.mia.pk)
                self.assertIsNone(approval_for(self.ticket, mia))
                self.assertNotIn(mia, possible_approvers(self.ticket))
                with self.assertRaises(CannotDecide):
                    self.answer(mia, "approved")
                if mia.is_active:
                    self.assertNotEqual(self.get(mia).status_code, 200)
                User.objects.filter(pk=self.mia.pk).update(**kept)

    def test_the_choice_does_not_move_with_the_account(self):
        beta = Organization.objects.create(name="Beta", slug="beta", ticket_key_prefix="BET")
        User.objects.filter(pk=self.mia.pk).update(organization=beta)
        theirs = Ticket.objects.create(title="T", organization=beta)
        self.assertNotIn(self.mia, possible_approvers(theirs))


class TellingTests(CustomerApproverCase):
    def test_the_email_is_not_a_way_into_the_conversation(self):
        Inbox.objects.create(name="A", email_address="help@a.com", is_default=True)
        self.ask(self.mia, self.ann)
        mails = {row.to_addr: row for row in OutboundEmail.objects.all()}
        self.assertEqual(set(mails), {"mia@x.com", "ann@x.com"})
        self.assertIn("Reply-To", mails["ann@x.com"].headers)
        self.assertNotIn("Reply-To", mails["mia@x.com"].headers)
        self.assertNotIn(self.ticket.reply_token, str(vars(mails["mia@x.com"])))
        self.assertIn(self.url, mails["mia@x.com"].body)
        self.assertEqual(self.mia.notifications.count(), 1)

    def test_their_list_shows_what_waits(self):
        lists = reverse("tickets:customer_tickets")
        self.assertNotContains(self.get(self.mia, lists), "Waiting for your approval")
        self.ask(self.mia)
        self.assertContains(self.get(self.mia, lists), "Waiting for your approval")
        self.assertContains(self.get(self.mia, lists), self.url)
        self.assertNotContains(self.get(self.other, lists), "Laptop")
        self.answer(self.mia, "approved")
        self.assertNotContains(self.get(self.mia, lists), "Laptop")

    def test_forms_and_rules_can_name_them(self):
        form = RequestForm.objects.create(
            name="Laptop", approval_required=True, organization=self.home
        )
        self.client.force_login(self.ann)
        edit = reverse("console:reqform_edit", args=[form.pk])
        self.assertContains(self.client.get(edit), "mia (customer)")
        data = {"name": "Laptop", "order": 0, "is_active": "on", "approval_required": "on"}
        self.client.post(edit, data | {"approvers": [self.other.pk]})
        self.assertFalse(form.approvers.exists())
        self.client.post(edit, data | {"approvers": [self.mia.pk]})
        self.assertEqual(list(form.approvers.all()), [self.mia])

        AutomationRule.objects.create(
            name="R",
            trigger="on_reply",
            actions=[{"type": "request_approval", "value": "mia,other"}],
        )
        run_rules(self.ticket, "on_reply")
        self.assertEqual(self.states(), {"mia": "pending"})
        self.assertIn("Cannot approve tickets: other", self.events())


class SettingsTests(CustomerApproverCase):
    def set(self, by, person, value="1"):
        self.client.force_login(by)
        url = reverse("console:approver_set", args=[person.pk])
        response = self.client.post(url, {"approver": value}, follow=True)
        person.refresh_from_db()
        return response

    def test_an_admin_adds_and_removes_them(self):
        page = reverse("console:approver_list")
        self.assertContains(self.get(self.ann, page + "?q=other"), "other@x.com")
        self.assertNotContains(self.get(self.ann, page + "?q=agent"), "agent@x.com")
        self.set(self.ann, self.other)
        self.assertEqual(self.other.approves_in, self.home)
        entry = LogEntry.objects.get()
        self.assertEqual((entry.user, entry.object_id), (self.ann, str(self.other.pk)))
        self.assertIn("Made an approver", entry.change_message)
        self.assertNotContains(self.get(self.ann, page + "?q=other"), ">Add</button>")
        self.ask(self.other)
        self.assertContains(self.set(self.ann, self.other, "0"), "still wait for their answer: 1")
        self.assertIsNone(self.other.approves_in)

    def test_only_admins_and_only_their_own_customers(self):
        for person in (self.bob, self.mia):
            self.set(person, self.other)
            self.assertIsNone(self.other.approves_in)
        beta = Organization.objects.create(name="Beta", slug="beta", ticket_key_prefix="BET")
        theirs = self.person("theirs", "customer", organization=beta)
        for person in (theirs, self.bob):
            self.assertEqual(self.set(self.ann, person).status_code, 404)
            self.assertIsNone(person.approves_in)

    @patch("apps.licensing.service.has_feature", new=lambda slug: True)
    def test_the_api_still_shows_them_their_own_tickets_only(self):
        self.ask(self.mia)
        answer = self.get(self.mia, reverse("api:ticket-detail", args=[self.ticket.pk]))
        self.assertIn(answer.status_code, (403, 404))
