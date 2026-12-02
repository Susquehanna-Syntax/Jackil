"""Deleting an account keeps the ticket history (issue #11)."""

from django.template import Context, Template
from django.test import TestCase

from apps.accounts.models import User
from apps.tickets.models import DELETED_USER_LABEL, Ticket, TicketMessage
from apps.tickets.services import post_message, record_system_event


def make_user(username, role):
    return User.objects.create_user(username, f"{username}@x.com", "pw", role=role)


class DeleteCreatorKeepsTicketTest(TestCase):
    def setUp(self):
        self.customer = make_user("cora", "customer")
        self.agent = make_user("ari", "agent")
        self.ticket = Ticket.objects.create(
            title="Laptop won't boot", description="Dead since Tuesday", created_by=self.customer
        )

    def test_ticket_survives_the_creator_being_deleted(self):
        pk = self.ticket.pk
        post_message(self.ticket, self.customer, "Any news?", kind="reply")
        record_system_event(self.ticket, self.agent, "Priority set to high.")

        self.customer.delete()

        self.assertTrue(Ticket.objects.filter(pk=pk).exists())
        messages = TicketMessage.objects.filter(ticket_id=pk)
        self.assertEqual(messages.count(), 2)
        self.assertIsNone(Ticket.objects.get(pk=pk).created_by_id)

    def test_their_messages_survive_too(self):
        reply = post_message(self.ticket, self.agent, "Power lead reseated.", kind="reply")
        notes = make_user("noel", "agent")
        note = TicketMessage.objects.create(
            ticket=self.ticket, author=notes, kind="note", body="warranty check", is_public=False
        )

        notes.delete()

        self.assertTrue(TicketMessage.objects.filter(pk=reply.pk).exists())
        self.assertIsNone(TicketMessage.objects.get(pk=note.pk).author_id)

    def test_creator_display_names_the_placeholder_once_they_are_gone(self):
        named = make_user("brin", "agent")
        named.first_name, named.last_name = "Brin", "Osei"
        named.save()
        ticket = Ticket.objects.create(title="Second monitor", description="D", created_by=named)
        self.assertEqual(ticket.creator_display(), "Brin Osei")
        named.delete()
        ticket.refresh_from_db()
        self.assertEqual(ticket.creator_display(), DELETED_USER_LABEL)

    def test_messages_of_another_kind_keep_their_own_author_label(self):
        event = record_system_event(self.ticket, self.agent, "Priority set to high.")
        mail = TicketMessage.objects.create(
            ticket=self.ticket, kind="incoming_email", body="fw", from_email="peer@x.com"
        )
        reply = post_message(self.ticket, self.customer, "Any news?", kind="reply")

        self.agent.delete()
        self.customer.delete()

        self.assertEqual(TicketMessage.objects.get(pk=event.pk).author_display, "System")
        self.assertEqual(TicketMessage.objects.get(pk=mail.pk).author_display, "peer@x.com")
        self.assertTrue(TicketMessage.objects.filter(pk=reply.pk).exists())


class DeletedAuthorTagTest(TestCase):
    def setUp(self):
        self.customer = make_user("cora", "customer")
        self.agent = make_user("ari", "agent")
        self.ticket = Ticket.objects.create(
            title="Router resets", description="D", created_by=self.customer
        )

    def render_author(self, message, orphaned=()):
        tpl = Template("{% load tickets_tags %}{% message_author m ids %}")
        return tpl.render(Context({"m": message, "ids": set(orphaned)}))

    def test_account_message_without_its_author_shows_the_placeholder(self):
        reply = post_message(self.ticket, self.customer, "Any news?", kind="reply")
        self.customer.delete()
        reply.refresh_from_db()
        self.assertEqual(self.render_author(reply, {reply.pk}), DELETED_USER_LABEL)

    def test_only_the_messages_named_as_orphaned_change_label(self):
        mine = post_message(self.ticket, self.customer, "Any news?", kind="reply")
        theirs = post_message(self.ticket, self.agent, "Looking now.", kind="reply")
        self.assertEqual(self.render_author(mine, {theirs.pk}), "cora")
        self.assertEqual(self.render_author(theirs, {theirs.pk}), "ari")

    def test_system_row_is_not_relabelled(self):
        event = record_system_event(self.ticket, self.agent, "Priority set to high.")
        self.agent.delete()
        event.refresh_from_db()
        self.assertEqual(self.render_author(event, ()), "System")


class DeletedCreatorPagesTest(TestCase):
    def setUp(self):
        self.customer = make_user("cora", "customer")
        self.agent = make_user("ari", "agent")
        self.ticket = Ticket.objects.create(
            title="Laptop won't boot", description="Dead since Tuesday", created_by=self.customer
        )

    def test_agent_sees_the_ticket_with_the_placeholder(self):
        post_message(self.ticket, self.customer, "Any news?", kind="reply")
        self.customer.delete()

        self.client.force_login(self.agent)
        detail = self.client.get(f"/tickets/{self.ticket.pk}/")
        self.assertEqual(detail.status_code, 200)
        body = detail.content.decode()
        self.assertIn("Laptop won&#x27;t boot", body)
        self.assertIn(DELETED_USER_LABEL, body)

        listing = self.client.get("/tickets/")
        self.assertEqual(listing.status_code, 200)
        self.assertIn(DELETED_USER_LABEL, listing.content.decode())

    def test_system_and_mail_rows_keep_their_own_labels(self):
        record_system_event(self.ticket, self.agent, "Priority set to high.")
        TicketMessage.objects.create(
            ticket=self.ticket, kind="incoming_email", body="hi", from_email="someone@x.com"
        )
        reply = post_message(self.ticket, self.customer, "Any news?", kind="reply")

        self.customer.delete()

        self.client.force_login(self.agent)
        body = self.client.get(f"/tickets/{self.ticket.pk}/").content.decode()
        self.assertIn("Priority set to high.", body)
        self.assertIn("someone@x.com", body)
        self.assertIn(DELETED_USER_LABEL, body)
        self.assertEqual(TicketMessage.objects.get(pk=reply.pk).kind, "reply")

    def test_search_lists_the_ticket_of_a_deleted_creator(self):
        self.customer.delete()
        self.client.force_login(self.agent)
        body = self.client.get("/search/?q=Laptop").content.decode()
        self.assertIn("Laptop won&#x27;t boot", body)
        self.assertIn(DELETED_USER_LABEL, body)
