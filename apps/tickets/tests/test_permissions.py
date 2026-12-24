import re

from django.conf import settings
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.tickets.models import Attachment, Ticket, TicketMessage
from apps.tickets.permissions import (
    can_download_attachment,
    can_post_internal,
    can_see_internal,
    can_view_ticket,
    is_customer,
    is_staff,
    visible_messages,
)


class VisibleMessagesTest(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.customer)
        TicketMessage.objects.create(
            ticket=self.ticket, kind="reply", is_public=True, body="public"
        )
        TicketMessage.objects.create(ticket=self.ticket, kind="note", is_public=False, body="note")

    def test_visible_messages_hides_notes_from_customer(self):
        customer_msgs = visible_messages(self.customer, self.ticket)
        self.assertEqual(customer_msgs.count(), 1)
        self.assertTrue(customer_msgs.first().is_public)

        agent_msgs = visible_messages(self.agent, self.ticket)
        self.assertEqual(agent_msgs.count(), 2)


class CanViewTicketTest(TestCase):
    def setUp(self):
        self.creator = User.objects.create_user(
            username="creator", password="pass", role="customer"
        )
        self.other_customer = User.objects.create_user(
            username="other", password="pass", role="customer"
        )
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.admin = User.objects.create_user(username="admin", password="pass", role="admin")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.creator)

    def test_can_view_ticket(self):
        self.assertTrue(can_view_ticket(self.creator, self.ticket))
        self.assertFalse(can_view_ticket(self.other_customer, self.ticket))
        self.assertTrue(can_view_ticket(self.agent, self.ticket))
        self.assertTrue(can_view_ticket(self.admin, self.ticket))


class CanPostInternalTest(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.admin = User.objects.create_user(username="admin", password="pass", role="admin")
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")

    def test_can_post_internal(self):
        self.assertTrue(can_post_internal(self.agent))
        self.assertTrue(can_post_internal(self.admin))
        self.assertFalse(can_post_internal(self.customer))


class IsCustomerTest(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.admin = User.objects.create_user(username="admin", password="pass", role="admin")

    def test_is_customer(self):
        self.assertTrue(is_customer(self.customer))
        self.assertFalse(is_customer(self.agent))
        self.assertFalse(is_customer(self.admin))


class IsStaffTest(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.admin = User.objects.create_user(username="admin", password="pass", role="admin")

    def test_is_staff(self):
        self.assertTrue(is_staff(self.agent))
        self.assertTrue(is_staff(self.admin))
        self.assertFalse(is_staff(self.customer))


class CanSeeInternalTest(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.admin = User.objects.create_user(username="admin", password="pass", role="admin")

    def test_can_see_internal(self):
        self.assertTrue(can_see_internal(self.agent))
        self.assertTrue(can_see_internal(self.admin))
        self.assertFalse(can_see_internal(self.customer))


class CanDownloadAttachmentTest(TestCase):
    def setUp(self):
        self.creator = User.objects.create_user(
            username="creator", password="pass", role="customer"
        )
        self.other_customer = User.objects.create_user(
            username="other", password="pass", role="customer"
        )
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.admin = User.objects.create_user(username="admin", password="pass", role="admin")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.creator)
        self.public_msg = TicketMessage.objects.create(
            ticket=self.ticket, kind="reply", is_public=True, body="public"
        )
        self.private_msg = TicketMessage.objects.create(
            ticket=self.ticket, kind="note", is_public=False, body="note"
        )

    def _attachment(self, message=None):
        # Unsaved instance: the helper only reads ticket and message.
        return Attachment(ticket=self.ticket, message=message)

    def test_staff_can_download_private_message_attachment(self):
        attachment = self._attachment(self.private_msg)
        self.assertTrue(can_download_attachment(self.agent, attachment))
        self.assertTrue(can_download_attachment(self.admin, attachment))

    def test_creator_can_download_public_message_attachment(self):
        attachment = self._attachment(self.public_msg)
        self.assertTrue(can_download_attachment(self.creator, attachment))

    def test_creator_can_download_ticket_level_attachment(self):
        attachment = self._attachment(None)
        self.assertTrue(can_download_attachment(self.creator, attachment))

    def test_creator_cannot_download_private_message_attachment(self):
        attachment = self._attachment(self.private_msg)
        self.assertFalse(can_download_attachment(self.creator, attachment))

    def test_other_customer_cannot_download_any_attachment(self):
        self.assertFalse(can_download_attachment(self.other_customer, self._attachment(None)))
        self.assertFalse(
            can_download_attachment(self.other_customer, self._attachment(self.public_msg))
        )


class AttachmentDownloadViewTest(TestCase):
    def setUp(self):
        self.creator = User.objects.create_user(
            username="creator", password="pass", role="customer"
        )
        self.other_customer = User.objects.create_user(
            username="other", password="pass", role="customer"
        )
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.creator)
        self.public_msg = TicketMessage.objects.create(
            ticket=self.ticket, kind="reply", is_public=True, body="public"
        )
        self.private_msg = TicketMessage.objects.create(
            ticket=self.ticket, kind="note", is_public=False, body="note"
        )
        self.attachments = []

    def tearDown(self):
        for attachment in self.attachments:
            attachment.file.delete(save=False)

    def _download(self, user, attachment):
        self.client.force_login(user)
        return self.client.get(reverse("tickets:attachment_download", args=[attachment.pk]))

    def _attachment(self, message):
        # Write a real file: with a missing file the view 404s for the wrong
        # reason and the access decision is never exercised.
        attachment = Attachment.objects.create(
            ticket=self.ticket,
            message=message,
            original_name="doc.txt",
            file=ContentFile(b"payload", name="doc.txt"),
        )
        self.attachments.append(attachment)
        return attachment

    def test_attachment_download_for_customer_private_message_is_404(self):
        response = self._download(self.creator, self._attachment(self.private_msg))
        self.assertEqual(response.status_code, 404)

    def test_attachment_download_for_customer_public_message_is_200(self):
        response = self._download(self.creator, self._attachment(self.public_msg))
        self.assertEqual(response.status_code, 200)

    def test_attachment_download_for_customer_ticket_level_is_200(self):
        response = self._download(self.creator, self._attachment(None))
        self.assertEqual(response.status_code, 200)

    def test_attachment_download_for_agent_private_message_is_200(self):
        response = self._download(self.agent, self._attachment(self.private_msg))
        self.assertEqual(response.status_code, 200)

    def test_attachment_download_for_other_customer_is_404(self):
        response = self._download(self.other_customer, self._attachment(self.public_msg))
        self.assertEqual(response.status_code, 404)


class ViewsRoleHelpersGuardTest(SimpleTestCase):
    """Roles are compared in permissions.py only; views must call the helpers.

    Same shape as the CSS integrity guard: scan the source, fail on the
    pattern, name the offending line.
    """

    def test_views_use_role_helpers(self):
        source = (settings.BASE_DIR / "apps/tickets/views.py").read_text()
        offender = re.compile(r"\.role\s+(?:not\s+)?(?:==|\bin\b)")
        for m in offender.finditer(source):
            line = source[: m.start()].count("\n") + 1
            self.fail(f"apps/tickets/views.py line {line} compares .role directly: {m.group(0)!r}")
