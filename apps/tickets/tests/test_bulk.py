from django.urls import reverse

from apps.inbox.models import OutboundEmail
from apps.notifications.models import Notification
from apps.tenancy.models import Organization
from apps.tickets.family import NotAParent, set_parent
from apps.tickets.models import Ticket

from .test_merge import MergeCase


class BulkActionTests(MergeCase):
    def bulk(self, *tickets, **data):
        data["ids"] = [ticket.pk for ticket in tickets]
        answer = self.client.post(reverse("tickets:ticket_bulk"), data, follow=True)
        for ticket in tickets:
            ticket.refresh_from_db()
        return answer

    def test_bulk_changes_each_ticket(self):
        answer = self.bulk(
            self.target, self.source, status="pending", priority="high", tag="paper", query="page=2"
        )
        for ticket in (self.target, self.source):
            self.assertEqual((ticket.status, ticket.priority), ("pending", "high"))
            self.assertEqual(ticket.tag_list, ["paper"])
            # Through the status service.
            self.assertIn("Status changed from Open to Pending", self.events(ticket))
        self.assertEqual(answer.redirect_chain[0][0], "/tickets/?page=2")
        self.assertContains(answer, "2 tickets updated.")

    def test_bulk_assign_tells_the_person_once(self):
        zoe = self.person("zoe", "agent")
        self.bulk(self.target, self.source, assign=zoe.pk)
        self.assertEqual([self.target.assigned_to, self.source.assigned_to], [zoe, zoe])
        self.assertEqual(list(self.source.assigned_users.all()), [zoe])
        self.assertEqual(Notification.objects.filter(recipient=zoe).count(), 1)
        self.assertFalse(OutboundEmail.objects.filter(to_addr="zoe@x.com").exists())

    def test_bulk_leaves_out_what_is_not_theirs_to_change(self):
        beta = Organization.objects.create(name="Beta", slug="beta")
        elsewhere = self.ticket("B", self.bob, organization=beta)
        outsider = self.person("out", "agent", organization=beta)
        self.bulk(elsewhere, status="closed")
        self.assertEqual(elsewhere.status, "open")
        self.assertEqual(self.bulk(self.target, assign=outsider.pk).status_code, 400)
        self.client.force_login(self.ana)
        self.assertEqual(self.bulk(self.target, status="closed").status_code, 403)
        self.assertEqual(self.target.status, "open")

    def test_bulk_refuses_nonsense(self):
        for data in ({"status": "awaiting_approval"}, {"priority": "x"}, {"assign": "x"}):
            self.assertEqual(self.bulk(self.target, **data).status_code, 400)
        many = {"ids": range(1, 202), "status": "closed"}
        self.assertEqual(self.client.post(reverse("tickets:ticket_bulk"), many).status_code, 400)
        self.assertContains(self.bulk(status="closed"), "Choose tickets")

    def test_bulk_leaves_merged_tickets_and_parents_alone(self):
        self.merge()
        child = self.ticket("Child", self.ana, parent=self.target)
        answer = self.bulk(self.source, self.target, status="closed", priority="low")
        self.assertContains(answer, "merged into another ticket")
        self.assertContains(answer, "open child tickets")
        self.assertEqual((self.target.status, self.target.priority), ("open", "medium"))
        self.bulk(self.target, child, status="closed")
        self.assertEqual((self.target.status, child.status), ("closed", "closed"))


class ParentTests(MergeCase):
    def put_under(self, ticket, typed):
        url = reverse("tickets:ticket_parent", args=[ticket.pk])
        answer = self.client.post(url, {"parent": typed}, follow=True)
        ticket.refresh_from_db()
        return answer

    def close(self, ticket, **data):
        url = reverse("tickets:ticket_detail", args=[ticket.pk])
        answer = self.client.post(url, {"action": "manage", "close": "1", **data})
        for row in (self.target, self.source):
            row.refresh_from_db()
        return answer

    def test_children_listed_on_detail(self):
        self.put_under(self.source, self.target.key.lower())
        self.assertEqual(self.source.parent, self.target)
        self.assertContains(self.page(self.target), "Printer again")
        self.assertIn(f"Made a child of {self.target.key}", self.events(self.source))
        self.put_under(self.source, "")
        self.assertIsNone(self.source.parent)

    def test_cannot_make_ticket_its_own_ancestor(self):
        third = self.ticket("Third", self.ana)
        set_parent(self.source, self.target, self.agent)
        set_parent(third, self.source, self.agent)
        for parent in (self.target, third):
            with self.assertRaises(NotAParent):
                set_parent(self.target, parent, self.agent)
        self.assertContains(self.put_under(self.target, third.key), "cannot be its own parent")

    def test_a_parent_is_of_the_same_organization(self):
        beta = Organization.objects.create(name="Beta", slug="beta")
        elsewhere = self.ticket("B", self.bob, organization=beta)
        Ticket.objects.filter(pk=elsewhere.pk).update(key="BET-1")
        self.assertContains(self.put_under(self.source, "BET-1"), "There is no ticket BET-1")
        with self.assertRaises(NotAParent):
            set_parent(self.source, elsewhere, self.agent)

    def test_close_with_open_children_warns_without_override(self):
        set_parent(self.source, self.target, self.agent)
        answer = self.close(self.target, priority="high")
        self.assertContains(answer, "has open child tickets")
        self.assertContains(answer, 'name="priority" value="high"')
        self.assertEqual((self.target.status, self.target.priority), ("open", "medium"))

    def test_close_with_override_proceeds(self):
        set_parent(self.source, self.target, self.agent)
        self.close(self.target, override="1")
        self.assertEqual((self.target.status, self.source.status), ("closed", "open"))

    def test_close_children_option_closes_children(self):
        grandchild = self.ticket("Grandchild", self.ana, parent=self.source)
        set_parent(self.source, self.target, self.agent)
        self.close(self.target, close_children="1")
        grandchild.refresh_from_db()
        statuses = {t.status for t in (self.target, self.source, grandchild)}
        self.assertEqual(statuses, {"closed"})
        self.assertIn(f"Finished together with {self.target.key}", self.events(self.source))

    def test_the_edit_page_asks_as_well(self):
        set_parent(self.source, self.target, self.agent)
        url = reverse("tickets:ticket_edit", args=[self.target.pk])
        data = {"title": "New", "status": "resolved", "requester": self.ana.pk}
        self.assertContains(self.client.post(url, data), "has open child tickets")
        self.client.post(url, {**data, "close_children": "1"})
        for ticket in (self.target, self.source):
            ticket.refresh_from_db()
            self.assertEqual(ticket.status, "resolved")
        self.assertEqual(self.target.title, "New")


class ApiTests(MergeCase):
    def patch(self, ticket, **data):
        url = f"/api/v1/tickets/{ticket.pk}/"
        return self.client.patch(url, data, content_type="application/json")

    def test_parent_set_via_api(self):
        answer = self.patch(self.source, parent=self.target.pk)
        self.assertEqual(answer.json()["parent"], self.target.pk)
        self.assertEqual(self.patch(self.target, parent=self.source.pk).status_code, 400)
        beta = Organization.objects.create(name="Beta", slug="beta")
        elsewhere = self.ticket("B", self.bob, organization=beta)
        self.assertEqual(self.patch(self.source, parent=elsewhere.pk).status_code, 400)
        self.assertEqual(self.patch(self.source, priority="low").json()["parent"], self.target.pk)
        self.assertIsNone(self.patch(self.source, parent=None).json()["parent"])

    def test_a_merged_ticket_answers_where_it_went(self):
        self.merge()
        url = f"/api/v1/tickets/{self.source.pk}/"
        self.assertEqual(self.client.get(url).json()["merged_into"], self.target.pk)
        self.assertEqual(self.patch(self.source, status="open").status_code, 400)
        answer = self.client.post(f"{url}messages/", {"body": "Hi"})
        self.assertEqual(answer.status_code, 409)
