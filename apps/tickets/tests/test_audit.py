import csv
import io
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.projects import service as project_service
from apps.projects.models import IssueEvent
from apps.tickets.models import Ticket, TicketEvent


class AuditLogTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            username="audit-customer", password="pw", role="customer"
        )
        self.agent = User.objects.create_user(username="audit-agent", password="pw", role="agent")
        self.other_agent = User.objects.create_user(
            username="audit-other", password="pw", role="agent"
        )
        self.admin = User.objects.create_user(username="audit-admin", password="pw", role="admin")
        self.ticket = Ticket.objects.create(title="Audit ticket", created_by=self.customer)
        TicketEvent.objects.filter(ticket=self.ticket).delete()
        project = project_service.create_project(self.admin, "AUD", "Audit project")
        self.issue = project_service.create_issue(self.admin, project, title="Audit issue")
        IssueEvent.objects.filter(issue=self.issue).delete()
        self.client.force_login(self.agent)

    def url(self):
        return reverse("tickets:audit_log")

    def enable_business(self):
        patcher = patch("apps.licensing.service.has_feature", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def make_events(self):
        now = timezone.now()
        ticket_event = TicketEvent.objects.create(
            ticket=self.ticket,
            actor=self.agent,
            kind="status",
            field="status",
            old_value="open",
            new_value="pending",
            created_at=now - timedelta(hours=1),
        )
        issue_event = IssueEvent.objects.create(
            issue=self.issue,
            actor=self.other_agent,
            kind="points",
            data={"from": 3, "to": 5},
            created_at=now,
        )
        return ticket_event, issue_event

    def test_audit_hidden_without_feature(self):
        with patch("apps.licensing.service.has_feature", return_value=False):
            response = self.client.get(self.url())
        self.assertEqual(response.status_code, 402)
        self.assertContains(response, "part of SQSY Business", status_code=402)

    def test_audit_lists_ticket_and_issue_events_merged(self):
        self.enable_business()
        ticket_event, issue_event = self.make_events()

        response = self.client.get(self.url())

        self.assertEqual(response.status_code, 200)
        rows = response.context["rows"]
        self.assertEqual([row["key"] for row in rows], [self.issue.key, self.ticket.display_key])
        self.assertEqual(
            [row["time"] for row in rows], [issue_event.created_at, ticket_event.created_at]
        )
        self.assertEqual((rows[0]["field"], rows[0]["old"], rows[0]["new"]), ("points", 3, 5))
        self.assertEqual(
            (rows[1]["field"], rows[1]["old"], rows[1]["new"]), ("status", "open", "pending")
        )

    def test_csv_export_has_header_and_rows(self):
        self.enable_business()
        self.make_events()

        response = self.client.get(self.url(), {"format": "csv"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv")
        content = (
            b"".join(response.streaming_content)
            if getattr(response, "streaming", False)
            else response.content
        )
        rows = list(csv.reader(io.StringIO(content.decode())))
        self.assertEqual(rows[0], ["Key", "Title", "Field", "Old", "New", "Actor", "Time"])
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1][0], self.issue.key)
        self.assertEqual(rows[2][0], self.ticket.display_key)

    def test_customer_cannot_access_audit(self):
        self.enable_business()
        self.client.force_login(self.customer)

        response = self.client.get(self.url())

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("tickets:dashboard"))

    def test_audit_filters_by_actor_and_date(self):
        self.enable_business()
        ticket_event, _ = self.make_events()
        TicketEvent.objects.create(
            ticket=self.ticket,
            actor=self.other_agent,
            kind="priority",
            field="priority",
            old_value="low",
            new_value="high",
            created_at=ticket_event.created_at - timedelta(days=2),
        )

        response = self.client.get(
            self.url(),
            {
                "actor": self.agent.username,
                "from": (ticket_event.created_at - timedelta(minutes=1)).date().isoformat(),
                "to": (ticket_event.created_at + timedelta(minutes=1)).date().isoformat(),
            },
        )

        self.assertEqual(response.status_code, 200)
        times = [row["time"] for row in response.context["rows"]]
        self.assertEqual(times, [ticket_event.created_at])

    def test_audit_navigation_follows_feature(self):
        listing_url = reverse("tickets:ticket_list")
        with patch("apps.licensing.service.has_feature", return_value=False):
            response = self.client.get(listing_url)
        self.assertNotContains(response, self.url())

        self.enable_business()
        response = self.client.get(listing_url)
        self.assertContains(response, self.url())

    def test_bad_filters_are_ignored(self):
        self.enable_business()
        self.make_events()
        for query in ({"from": "2026-02-31"}, {"to": "x"}, {"page": "x"}, {"page": "0"}):
            with self.subTest(query=query):
                self.assertEqual(len(self.client.get(self.url(), query).context["rows"]), 2)
        self.assertEqual(self.client.get(self.url(), {"page": "99999"}).status_code, 200)

    def test_system_changes(self):
        self.enable_business()
        self.make_events()
        TicketEvent.objects.create(ticket=self.ticket, kind="sla", field="sla", new_value="paused")
        rows = self.client.get(self.url(), {"actor": "system"}).context["rows"]
        self.assertEqual([(row["actor"], row["new"]) for row in rows], [("System", "paused")])

    def test_ids_are_shown_as_names(self):
        self.enable_business()
        project = self.issue.project
        first, second = project.columns.all()[:2]
        sprint = project.sprints.create(name="Sprint 7")
        for kind, data in (
            ("moved", {"from": first.pk, "to": second.pk}),
            ("sprint_added", {"sprint": sprint.pk}),
            ("sprint_removed", {"sprint": 999}),
            ("assigned", {"assignee": self.agent.pk}),
            ("points", {"from": None, "to": 2}),
            ("created", None),
        ):
            IssueEvent.objects.create(issue=self.issue, kind=kind, data=data or {})
        rows = self.client.get(self.url()).context["rows"]
        self.assertEqual(
            [(row["field"], row["old"], row["new"]) for row in reversed(rows)],
            [
                ("column", first.name, second.name),
                ("sprint", "", "Sprint 7"),
                ("sprint", "", ""),
                ("assignee", "", "audit-agent"),
                ("points", "", 2),
                ("created", "", ""),
            ],
        )

    def test_pages(self):
        self.enable_business()
        self.make_events()
        for number in range(3):
            TicketEvent.objects.create(ticket=self.ticket, kind="due", field=f"n{number}")
        with patch("apps.tickets.audit.PAGE_SIZE", 2):
            seen, query = [], "page=1"
            while query:
                context = self.client.get(f"{self.url()}?{query}").context
                seen.append([row["field"] for row in context["rows"]])
                query = context["older_query"]
        self.assertEqual(seen, [["n2", "n1"], ["n0", "points"], ["status"]])

    def test_a_formula_in_a_title_stays_text(self):
        self.enable_business()
        self.make_events()
        Ticket.objects.filter(pk=self.ticket.pk).update(title="=1+1")
        content = b"".join(self.client.get(self.url(), {"format": "csv"}).streaming_content)
        self.assertIn(b"'=1+1", content)

    def test_very_old_pages_are_for_the_csv(self):
        self.enable_business()
        with patch("apps.tickets.audit._rows", return_value=[]) as rows:
            self.client.get(self.url(), {"page": "99999"})
        self.assertEqual(rows.call_args.kwargs["limit"], 100 * 100 + 1)
