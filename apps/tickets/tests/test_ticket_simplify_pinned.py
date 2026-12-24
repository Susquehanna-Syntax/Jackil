from unittest import mock

from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.tickets.events import ticket_priority_changed, ticket_status_changed
from apps.tickets.models import Ticket
from apps.tickets.services import AttachmentTooLarge, change_status_and_priority


def message_texts(response):
    return [str(message) for message in get_messages(response.wsgi_request)]


class StatusServicePinnedTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user(username="agent", password="p", role="agent")
        self.ticket = Ticket.objects.create(
            title="T", description="D", created_by=self.agent, priority="medium"
        )

    def test_validation_errors_are_exact_and_status_wins(self):
        with self.assertRaisesMessage(ValueError, "Invalid status: bogus"):
            change_status_and_priority(
                self.ticket, self.agent, status="bogus", priority="not-a-priority"
            )
        with self.assertRaisesMessage(ValueError, "Nobody was asked to approve this ticket."):
            change_status_and_priority(
                self.ticket, self.agent, status="awaiting_approval", priority="not-a-priority"
            )
        with self.assertRaisesMessage(ValueError, "Invalid priority: not-a-priority"):
            change_status_and_priority(self.ticket, self.agent, priority="not-a-priority")

    def test_merged_ticket_error_is_exact(self):
        target = Ticket.objects.create(title="Target", description="D", created_by=self.agent)
        Ticket.objects.filter(pk=self.ticket.pk).update(status="closed", merged_into=target)
        self.ticket.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "A merged ticket stays closed."):
            change_status_and_priority(self.ticket, self.agent, status="open")

    def test_events_save_and_signals_keep_their_order(self):
        calls = []
        with (
            mock.patch(
                "apps.tickets.services.record_system_event",
                side_effect=lambda *args, **kwargs: calls.append("event"),
            ),
            mock.patch.object(
                Ticket,
                "save",
                autospec=True,
                side_effect=lambda *args, **kwargs: calls.append("save"),
            ),
            mock.patch.object(
                ticket_priority_changed,
                "send",
                side_effect=lambda *args, **kwargs: calls.append("priority signal"),
            ),
            mock.patch.object(
                ticket_status_changed,
                "send",
                side_effect=lambda *args, **kwargs: calls.append("status signal"),
            ),
        ):
            change_status_and_priority(self.ticket, self.agent, status="closed", priority="high")
        self.assertEqual(calls, ["event", "event", "save", "priority signal", "status signal"])


class TicketPagesPinnedTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user(
            username="agent", email="agent@x.com", password="p", role="agent"
        )
        self.customer = User.objects.create_user(
            username="customer", email="customer@x.com", password="p", role="customer"
        )
        self.ticket = Ticket.objects.create(
            title="T", description="D", created_by=self.customer, priority="medium"
        )
        self.client.force_login(self.agent)

    def detail(self, ticket=None, **data):
        ticket = ticket or self.ticket
        return self.client.post(reverse("tickets:ticket_detail", args=[ticket.pk]), data)

    def test_detail_permission_error_is_exact(self):
        other = User.objects.create_user(username="other", password="p", role="customer")
        self.client.force_login(other)
        response = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("tickets:dashboard"))
        self.assertEqual(
            message_texts(response), ["You do not have permission to view this ticket."]
        )

    def test_merged_message_error_is_exact_and_writes_nothing(self):
        target = Ticket.objects.create(title="Target", description="D", created_by=self.customer)
        Ticket.objects.filter(pk=self.ticket.pk).update(merged_into=target)
        self.ticket.refresh_from_db()
        response = self.detail(body="Hello")
        self.assertEqual(
            message_texts(response),
            ["This ticket was merged into another one; write there."],
        )
        self.assertFalse(self.ticket.messages.filter(body="Hello").exists())

    def test_message_validation_error_is_exact(self):
        response = self.detail(body="Hello", cc="not-an-email")
        self.assertEqual(
            message_texts(response),
            ["Reply not sent. “not-an-email” is not an email address."],
        )
        self.assertFalse(self.ticket.messages.filter(body="Hello").exists())

    def test_attachment_error_is_exact(self):
        with mock.patch(
            "apps.tickets.views.post_message",
            side_effect=AttachmentTooLarge("big.txt", 10),
        ):
            response = self.detail(body="Hello")
        self.assertEqual(message_texts(response), ["Attachment 'big.txt' exceeds the size limit."])

    def test_customer_note_is_posted_as_a_reply(self):
        self.client.force_login(self.customer)
        response = self.detail(body="Hello", message_kind="note")
        self.assertEqual(message_texts(response), ["Reply posted."])
        message = self.ticket.messages.get(body="Hello")
        self.assertEqual((message.kind, message.is_public), ("reply", True))

    def test_manage_status_error_wins_and_is_exact(self):
        response = self.detail(action="manage", status="bogus", priority="bogus")
        self.assertEqual(message_texts(response), ["Invalid status: bogus"])
        self.ticket.refresh_from_db()
        self.assertEqual((self.ticket.status, self.ticket.priority), ("open", "medium"))

    def test_manage_priority_error_is_exact(self):
        response = self.detail(action="manage", status="open", priority="bogus")
        self.assertEqual(message_texts(response), ["Invalid priority: bogus"])
        self.ticket.refresh_from_db()
        self.assertEqual((self.ticket.status, self.ticket.priority), ("open", "medium"))

    def test_create_required_error_is_exact(self):
        response = self.client.post(reverse("tickets:ticket_create"), {})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(message_texts(response), ["Title and description are required."])

    def test_create_department_error_is_exact(self):
        response = self.client.post(
            reverse("tickets:ticket_create"),
            {"title": "T", "description": "D", "department": "bad"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(message_texts(response), ["Pick a department from the list."])

    def test_create_requester_error_is_exact(self):
        response = self.client.post(
            reverse("tickets:ticket_create"),
            {"title": "T", "description": "D", "requester": "bad"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(message_texts(response), ["Choose a requester from the list."])

    def edit_data(self, **overrides):
        data = {
            "title": "T",
            "description": "D",
            "status": "open",
            "priority": "medium",
            "ticket_type": "incident",
        }
        data.update(overrides)
        return data

    def test_edit_type_error_is_exact(self):
        url = reverse("tickets:ticket_edit", args=[self.ticket.pk])
        response = self.client.post(url, self.edit_data(ticket_type="bad"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(message_texts(response), ["Invalid ticket type: bad"])

    def test_edit_department_error_is_exact(self):
        url = reverse("tickets:ticket_edit", args=[self.ticket.pk])
        response = self.client.post(url, self.edit_data(department="bad"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(message_texts(response), ["Pick a department from the list."])

    def test_edit_requester_error_is_exact(self):
        url = reverse("tickets:ticket_edit", args=[self.ticket.pk])
        response = self.client.post(url, self.edit_data(requester="bad"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(message_texts(response), ["Choose a requester from the list."])

    def test_bulk_validation_bodies_are_exact(self):
        url = reverse("tickets:ticket_bulk")
        cases = [
            ({"ids": [self.ticket.pk], "status": "bad"}, "Unknown status."),
            ({"ids": [self.ticket.pk], "priority": "bad"}, "Unknown priority."),
            ({"ids": [self.ticket.pk], "assign": "bad"}, "Unknown assignee."),
            ({"ids": range(1, 202), "status": "closed"}, "At most 200 tickets at once."),
        ]
        for data, expected in cases:
            with self.subTest(expected=expected):
                response = self.client.post(url, data)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.content.decode(), expected)

    def test_bulk_empty_choice_message_is_exact(self):
        response = self.client.post(reverse("tickets:ticket_bulk"), {"status": "closed"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(message_texts(response), ["Choose tickets, and what to change."])
