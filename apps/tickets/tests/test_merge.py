from datetime import timedelta

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Department, User
from apps.inbox.ingest import ingest_email
from apps.inbox.models import Inbox, OutboundEmail
from apps.tenancy.models import Organization
from apps.tickets.approvals import request_approval
from apps.tickets.merge import CannotMerge, CannotSplit, merge_tickets, split_ticket
from apps.tickets.models import Attachment, Tag, Ticket
from apps.tickets.services import change_status_and_priority, post_message
from apps.timetracking.models import TimeEntry


class MergeCase(TestCase):
    def setUp(self):
        Inbox.objects.create(name="A", email_address="help@a.com", is_default=True)
        self.ana, self.bob = self.person("ana", "customer"), self.person("bob", "customer")
        self.agent = self.person("agent", "agent")
        self.target = self.ticket("Printer", self.ana)
        self.source = self.ticket("Printer again", self.ana)
        self.client.force_login(self.agent)

    def person(self, name, role, **extra):
        return User.objects.create_user(name, f"{name}@x.com", "p", role=role, **extra)

    def ticket(self, title, creator, **extra):
        return Ticket.objects.create(
            title=title, description=f"About {title}", created_by=creator, **extra
        )

    def attach(self, ticket, message, name="a.txt"):
        return Attachment.objects.create(
            ticket=ticket, message=message, file=ContentFile(b"x", name), original_name=name
        )

    def merge(self, *sources, target=None, **options):
        merged = merge_tickets(
            target or self.target, sources or [self.source], self.agent, **options
        )
        for ticket in (self.target, self.source):
            ticket.refresh_from_db()
        return merged

    def bodies(self, ticket):
        return list(ticket.messages.exclude(kind="system").values_list("body", flat=True))

    def events(self, ticket):
        return " / ".join(ticket.messages.filter(kind="system").values_list("body", flat=True))

    def page(self, ticket):
        return self.client.get(reverse("tickets:ticket_detail", args=[ticket.pk]))


class MergeTests(MergeCase):
    def test_merge_moves_messages_and_attachments(self):
        message = post_message(self.source, self.ana, "Still broken")
        note = post_message(self.source, self.agent, "Old model", kind="note")
        files = [self.attach(self.source, message), self.attach(self.source, None)]
        entry = TimeEntry.objects.create(
            ticket=self.source, user=self.agent, entry_date=timezone.now().date(), minutes=5
        )
        self.source.tags.set(Tag.from_text("paper"))
        self.source.assigned_users.set([self.agent])
        self.merge()

        self.assertEqual(self.bodies(self.source), [])
        self.assertEqual(
            self.bodies(self.target), ["About Printer again", "Still broken", "Old model"]
        )
        note.refresh_from_db()
        self.assertFalse(note.is_public)
        for row in (*files, entry):
            row.refresh_from_db()
            self.assertEqual(row.ticket, self.target)
        self.assertEqual(self.target.tag_list, ["paper"])
        self.assertIn(self.agent, self.target.watchers.all())

    def test_the_text_of_an_email_is_not_repeated(self):
        post_message(self.source, self.ana, "About Printer again", kind="incoming_email")
        self.merge()
        self.assertEqual(self.bodies(self.target), ["About Printer again"])

    def test_merged_source_is_closed(self):
        OutboundEmail.objects.all().delete()
        self.merge()
        self.assertEqual((self.source.status, self.source.merged_into), ("closed", self.target))
        self.assertIsNotNone(self.source.closed_at)
        self.assertIn(f"Merged into {self.target.key}", self.events(self.source))
        self.assertIn(f"Merged {self.source.key}", self.events(self.target))
        self.assertFalse(OutboundEmail.objects.exists(), "it is not finished for the customer")

    def test_a_merged_ticket_stays_closed_and_takes_no_messages(self):
        self.merge()
        with self.assertRaises(ValueError):
            change_status_and_priority(self.source, self.agent, status="open")
        url = reverse("tickets:ticket_detail", args=[self.source.pk])
        self.client.post(url, {"body": "Hello?"})
        self.client.post(url, {"action": "manage", "status": "open"})
        self.source.refresh_from_db()
        self.assertEqual((self.source.status, self.bodies(self.source)), ("closed", []))

    def test_merge_refuses_self(self):
        for sources in ([self.target], [], [self.target, self.source]):
            with self.assertRaises(CannotMerge):
                merge_tickets(self.target, sources, self.agent)

    def test_merge_refuses_what_cannot_be_joined(self):
        beta = Organization.objects.create(name="Beta", slug="beta")
        elsewhere = self.ticket("B", self.ana, organization=beta)
        with self.assertRaisesMessage(CannotMerge, "different organizations"):
            self.merge(elsewhere, share=True)
        change_status_and_priority(self.target, self.agent, status="resolved")
        with self.assertRaisesMessage(CannotMerge, "still open"):
            self.merge()
        change_status_and_priority(self.target, self.agent, status="open")
        self.merge()
        with self.assertRaisesMessage(CannotMerge, "merged already"):
            self.merge()

    def test_people_only_read_each_others_messages_if_the_agent_says_so(self):
        theirs = self.ticket("Printer 2", self.bob, cc="boss@x.com")
        with self.assertRaisesMessage(CannotMerge, "different people"):
            self.merge(theirs)
        self.assertEqual(self.bodies(self.target), [])
        self.merge(theirs, share=True)
        self.assertEqual(self.target.cc, "bob@x.com, boss@x.com")

    def test_the_same_account_with_another_address_is_somebody_else(self):
        other = self.ticket("P", self.ana, requester_email="team@y.com")
        with self.assertRaisesMessage(CannotMerge, "different people"):
            self.merge(other)

    def test_a_chain_points_to_its_end(self):
        third = self.ticket("Third", self.ana)
        self.merge()
        merge_tickets(third, [self.target], self.agent)
        self.source.refresh_from_db()
        self.assertEqual(self.source.merged_into, third)

    def test_children_follow_and_nobody_is_their_own_parent(self):
        child = self.ticket("Child", self.ana, parent=self.source)
        self.target.parent = self.source
        self.target.save()
        self.merge()
        child.refresh_from_db()
        self.assertEqual((child.parent, self.target.parent), (self.target, None))

    def test_a_waiting_approval_is_called_off(self):
        request_approval(self.source, [self.person("boss", "admin")], self.agent)
        self.merge()
        self.assertEqual(self.source.approvals.get().status, "cancelled")

    def test_reply_to_merged_source_goes_to_target(self):
        self.merge()
        mail = (
            "From: ana@x.com\r\nTo: help+t-{}@a.com\r\nSubject: Re: Printer\r\n"
            "Message-ID: <{}@x>\r\n\r\nThanks\r\n"
        )
        by_token = ingest_email(mail.format(self.source.reply_token, 1).encode())
        named = mail.replace("help+t-{}", "help").replace("Printer", f"[{self.source.key}] P")
        by_number = ingest_email(named.format(2).encode(), Inbox.objects.get())
        self.assertEqual([by_token["ticket"], by_number["ticket"]], [self.target] * 2)
        self.source.refresh_from_db()
        self.assertEqual(self.source.status, "closed")

    def test_customer_sees_merged_link_only_when_setting_on(self):
        theirs = self.ticket("Bob's", self.bob)
        self.merge()
        self.merge(theirs, share=True)
        self.client.force_login(self.ana)
        self.assertNotContains(self.page(self.source), self.target.key)
        with override_settings(SHOW_MERGED_LINK_TO_CUSTOMERS=True):
            self.assertContains(self.page(self.source), self.target.key)
            self.client.force_login(self.bob)
            self.assertNotContains(self.page(theirs), self.target.key)

    def test_the_page_asks_before_it_shares(self):
        theirs = self.ticket("Bob's", self.bob)
        url = reverse("tickets:ticket_merge")
        page = self.client.get(url, {"ids": [self.target.pk], "add": theirs.key.lower()})
        self.assertContains(page, "from different people")
        data = {"ids": [self.target.pk, theirs.pk], "target": self.target.pk}
        self.client.post(url, data)
        theirs.refresh_from_db()
        self.assertIsNone(theirs.merged_into)
        answer = self.client.post(url, {**data, "share": "1"})
        self.assertRedirects(answer, reverse("tickets:ticket_detail", args=[self.target.pk]))
        theirs.refresh_from_db()
        self.assertEqual(theirs.merged_into, self.target)

    def test_other_organizations_tickets_are_not_found(self):
        beta = Organization.objects.create(name="Beta", slug="beta")
        elsewhere = self.ticket("Secret", self.ana, organization=beta)
        url = reverse("tickets:ticket_merge")
        self.assertNotContains(self.client.get(url, {"ids": elsewhere.pk}), "Secret")
        self.client.post(
            url, {"ids": [self.target.pk, elsewhere.pk], "target": self.target.pk, "share": "1"}
        )
        elsewhere.refresh_from_db()
        self.assertIsNone(elsewhere.merged_into)

    def test_customers_cannot_merge_or_split(self):
        self.client.force_login(self.ana)
        data = {"ids": [self.target.pk, self.source.pk], "target": self.target.pk}
        self.assertEqual(self.client.post(reverse("tickets:ticket_merge"), data).status_code, 403)
        url = reverse("tickets:ticket_split", args=[self.source.pk])
        self.assertEqual(self.client.post(url, {"title": "T"}).status_code, 403)


class SplitTests(MergeCase):
    def setUp(self):
        super().setUp()
        self.first = post_message(self.source, self.ana, "It jams")
        self.note = post_message(self.source, self.agent, "She is right", kind="note")
        self.second = post_message(self.source, self.ana, "Also, my mouse is broken")

    def test_split_moves_selected_messages(self):
        self.source.department = Department.objects.create(name="IT")
        self.source.priority = "high"
        self.source.save()
        file = self.attach(self.source, self.second)
        url = reverse("tickets:ticket_split", args=[self.source.pk])
        self.assertContains(self.client.get(url), "my mouse is broken")
        self.client.post(url, {"title": "Mouse", "messages": [self.second.pk, self.note.pk]})
        new = Ticket.objects.get(title="Mouse")
        self.assertEqual(self.bodies(new), ["She is right", "Also, my mouse is broken"])
        self.assertEqual(self.bodies(self.source), ["It jams"])
        self.assertEqual((new.priority, new.department.name), ("high", "IT"))
        self.assertEqual((new.created_by, new.status), (self.ana, "open"))
        file.refresh_from_db()
        self.assertEqual(file.ticket, new)
        self.assertIn(f"Split from {self.source.key}", self.events(new))
        self.assertIn(f"Moved 2 messages to {new.key}", self.events(self.source))

    def test_a_note_never_becomes_the_description(self):
        new = split_ticket(self.source, [self.note.pk], self.agent, "Note")
        self.assertNotIn("She is right", new.description)
        new = split_ticket(self.source, [self.second.pk], self.agent, "Mouse")
        self.assertEqual(new.description, "Also, my mouse is broken")

    def test_split_only_takes_the_tickets_own_messages(self):
        other = post_message(self.target, self.ana, "Not yours")
        event = self.source.messages.create(kind="system", body="E", is_public=False)
        for ids in ([], [other.pk], [event.pk]):
            with self.assertRaises(CannotSplit):
                split_ticket(self.source, ids, self.agent, "T")
        with self.assertRaises(CannotSplit):
            split_ticket(self.source, [self.first.pk], self.agent, " ")
        self.assertEqual(Ticket.objects.count(), 2)


class DuplicateTests(MergeCase):
    def look(self, title, **extra):
        answer = self.client.get(reverse("tickets:ticket_duplicates"), {"title": title, **extra})
        return [row["key"] for row in answer.json()["tickets"]]

    def test_duplicate_found_for_similar_title(self):
        self.assertEqual(self.look("printer agaim", requester=self.ana.pk), [self.source.key])
        self.client.force_login(self.ana)
        self.assertEqual(self.look("Printer again"), [self.source.key])

    def test_no_duplicate_for_other_requester(self):
        self.client.force_login(self.bob)
        self.assertEqual(self.look("Printer again"), [])
        self.assertEqual(self.look("Printer again", requester=self.ana.pk), [])

    def test_old_and_finished_tickets_are_no_duplicates(self):
        self.client.force_login(self.ana)
        change_status_and_priority(self.source, self.agent, status="closed")
        self.assertEqual(self.look("Printer again"), [])
        Ticket.objects.filter(pk=self.target.pk).update(
            created_at=timezone.now() - timedelta(days=8)
        )
        self.assertEqual(self.look("Printer"), [])

    def test_create_not_blocked_by_duplicate_hint(self):
        self.client.force_login(self.ana)
        data = {"title": "Printer again", "description": "D"}
        self.client.post(reverse("tickets:ticket_create"), data)
        self.assertEqual(Ticket.objects.filter(title="Printer again").count(), 2)


class PresenceTests(MergeCase):
    def ping(self, person):
        self.client.force_login(person)
        return self.client.post(reverse("tickets:ticket_presence", args=[self.target.pk]))

    def test_presence_lists_other_viewers_within_60s(self):
        other = self.person("zoe", "agent")
        self.assertEqual(self.ping(other).json(), {"viewers": []})
        self.assertEqual(self.ping(self.agent).json(), {"viewers": ["zoe"]})
        self.assertEqual(self.target.presence.count(), 2)

    def test_presence_ignores_stale_rows(self):
        other = self.person("zoe", "agent")
        self.ping(other)
        self.target.presence.update(last_seen=timezone.now() - timedelta(seconds=90))
        self.assertEqual(self.ping(self.agent).json(), {"viewers": []})
        self.target.presence.filter(user=other).update(
            last_seen=timezone.now() - timedelta(hours=2)
        )
        self.ping(self.agent)
        self.assertEqual(self.target.presence.count(), 1)

    def test_customers_are_not_told_who_is_looking(self):
        self.assertEqual(self.ping(self.ana).status_code, 403)
