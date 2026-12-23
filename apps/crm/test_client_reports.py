"""Client reports: a month's numbers, the page they make, and when they are sent."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.inbox.models import Inbox, OutboundEmail
from apps.tickets.models import Ticket, TicketRating

from . import client_reports as monthly
from .models import ClientReport, ClientReportIssue
from .test_contracts import ContractCase

MARCH = date(2026, 3, 1)


def at(month, day, hour=12):
    return timezone.make_aware(datetime(2026, month, day, hour))


class ReportCase(ContractCase):
    def setUp(self):
        super().setUp()
        self.inbox = Inbox.objects.create(name="Desk", email_address="desk@us.example", active=True)

    def report(self, **data):
        return ClientReport.objects.create(
            **{
                "organization": self.org_b,
                "name": "Your month",
                "recipients": ["bo@beta.example", "bea@beta.example"],
                "active_since": at(1, 1),
            }
            | data
        )

    def made(self, title, opened, closed=None, org=None, **data):
        ticket = self.ticket(org or self.org_b)
        if closed:
            data |= {"status": "resolved", "closed_at": closed}
        Ticket.objects.filter(pk=ticket.pk).update(title=title, created_at=opened, **data)
        ticket.refresh_from_db()
        return ticket


class NumbersTests(ReportCase):
    def test_a_ticket_counts_in_the_month_it_was_opened_and_solved(self):
        self.made("Before and solved", at(2, 1), at(3, 2))
        self.made("In it", at(3, 31, 23), at(4, 1))
        self.made("After it", at(4, 1, 0))
        self.made("Somebody else's", at(3, 5), at(3, 6), org=self.gamma)
        merged = self.made("Merged away", at(3, 5))
        Ticket.objects.filter(pk=merged.pk).update(merged_into=Ticket.objects.first())
        data = monthly.gather(self.report(), MARCH)
        self.assertEqual(data["tickets"], {"opened": 1, "solved": 1, "open": 1})
        self.assertEqual([row["title"] for row in data["solved"]["rows"]], ["Before and solved"])
        self.assertEqual([row["title"] for row in data["open"]["rows"]], ["In it"])

    def test_how_fast_and_how_satisfied(self):
        quick = self.made(
            "Quick",
            at(3, 1),
            at(3, 1, 13),
            first_responded_at=at(3, 1, 13),
            resolution_due=at(3, 2),
        )
        self.made(
            "Slow", at(3, 1), at(3, 9), first_responded_at=at(3, 1, 15), resolution_due=at(3, 2)
        )
        TicketRating.objects.create(
            organization=self.org_b, ticket=quick, score=4, created_at=at(3, 2)
        )
        data = monthly.gather(self.report(), MARCH)
        self.assertEqual(data["speed"], {"first_answer": "2.0 hours", "on_time": 50, "promised": 2})
        self.assertEqual(data["ratings"], {"count": 1, "average": 4})

    def test_the_hours_are_billable_ones_and_those_of_the_contract(self):
        self.contract(included_hours=Decimal(10))
        self.time(date(2026, 3, 2), 2)
        self.time(date(2026, 3, 3), 1, billable=False)
        self.time(date(2026, 2, 3), 5)
        self.time(date(2026, 3, 3), 7, org=self.gamma)
        hours = monthly.gather(self.report(), MARCH)["hours"]
        self.assertEqual((hours["minutes"], len(hours["rows"])), (120, 1))
        self.assertEqual(
            hours["contract"], {"title": "Care", "block": False, "used": 120, "total": 600}
        )

    def test_only_what_was_chosen_and_never_a_chart_about_us(self):
        report = self.report(parts=["open"], charts=["ticket_volume", "agent_load", "nonsense"])
        data = monthly.gather(report, MARCH)
        self.assertEqual(set(data), {"parts", "open", "charts"})
        self.assertEqual([chart["kind"] for chart in data["charts"]], ["ticket_volume"])

    def test_every_chart_can_be_drawn_with_and_without_tickets(self):
        report = self.report(charts=list(monthly.CHARTS))
        for step in ("empty", "with one"):
            page = monthly.render(report, MARCH, monthly.gather(report, MARCH), at(4, 1))
            for entry in monthly.usable_charts().values():
                self.assertIn(entry["title"], page, step)
            self.made(
                "One", at(3, 1), at(3, 9), first_responded_at=at(3, 2), resolution_due=at(3, 2)
            )

    def test_a_day_on_which_nothing_was_on_time_is_still_drawn(self):
        chart = {"kind": "sla_compliance", "title": "SLA", "series": [["On time", [None, 0, 50]]]}
        line = monthly.drawing(chart)["lines"][0]
        self.assertEqual((line["heights"], line["says"]), ([0, 1, 24], "25%"))

    def test_what_people_type_is_text_on_the_page(self):
        self.made("<script>alert(1)</script>", at(3, 1))
        report = self.report(intro="<b>Hi</b>")
        page = monthly.render(report, MARCH, monthly.gather(report, MARCH), at(4, 1))
        self.assertNotIn("<script>", page)
        self.assertIn("&lt;b&gt;Hi", page)


class SendingTests(ReportCase):
    def test_each_person_gets_one_and_the_month_is_kept(self):
        report = self.report()
        self.made("Printer", at(3, 1), at(3, 2))
        self.assertEqual(monthly.send_due(at(4, 1, 8)), 1)
        emails = OutboundEmail.objects.filter(subject="Your month: March 2026")
        self.assertCountEqual(emails.values_list("to_addr", flat=True), report.recipients)
        self.assertIn("Printer", emails[0].html_body)
        self.assertNotIn(emails[1].to_addr, emails[0].html_body)
        Ticket.objects.all().update(title="Renamed")
        self.assertEqual(monthly.send_due(at(4, 2)), 0)
        self.assertEqual(monthly.send(report, MARCH), "")
        self.assertIn("Printer", OutboundEmail.objects.latest("pk").html_body)
        self.assertEqual(ClientReportIssue.objects.count(), 1)

    def test_when_it_is_due(self):
        self.report(day_of_month=5)
        for moment, sent in ((at(4, 4), 0), (at(4, 5, 6), 0), (at(4, 5, 7), 1), (at(4, 9), 0)):
            self.assertEqual(monthly.send_due(moment), sent, moment)

    def test_not_what_is_off_or_made_after_its_day_or_without_a_licence(self):
        self.report(enabled=False)
        self.report(active_since=at(4, 1, 9))
        self.assertEqual(monthly.send_due(at(4, 2)), 0)
        self.report()
        with patch("apps.licensing.service.has_feature", return_value=False):
            self.assertEqual(monthly.send_due(at(4, 2)), 0)

    def test_without_an_inbox_it_says_so_and_goes_out_later(self):
        report = self.report()
        Inbox.objects.update(active=False)
        self.assertEqual(monthly.send_due(at(4, 1, 8)), 0)
        report.refresh_from_db()
        self.assertIn("no active inbox", report.problem)
        Inbox.objects.update(active=True)
        self.assertEqual(monthly.send_due(at(4, 1, 9)), 1)
        report.refresh_from_db()
        self.assertEqual(report.problem, "")

    def test_nobody_who_moved_to_another_client_gets_it(self):
        report = self.report()
        person = User.objects.create_user(
            "bo", "Bo@beta.example", "pw", role="customer", organization=self.org_b
        )
        User.objects.filter(pk=person.pk).update(organization=self.gamma)
        self.assertEqual(monthly.send(report, MARCH), "")
        self.assertEqual(OutboundEmail.objects.get().to_addr, "bea@beta.example")
        report.refresh_from_db()
        self.assertIn("Left out, as they are at another client now: bo@", report.problem)
        report.recipients = ["bo@beta.example"]
        self.assertIn("Not sent", monthly.send(report, MARCH))
        self.assertEqual(OutboundEmail.objects.count(), 1)

    def test_claiming_the_address_of_a_contact_changes_nothing(self):
        report = self.report()
        for name, org in (("bo", self.org_b), ("gus", self.gamma)):
            User.objects.create_user(
                name, f"{name}@x.example", "pw", role="customer", organization=org
            )
        User.objects.filter(username__in=("bo", "gus")).update(email="bo@beta.example")
        self.assertEqual(monthly.send(report, MARCH), "")
        self.assertEqual(OutboundEmail.objects.count(), 2)

    def test_an_account_that_was_turned_off_here_does_not_count(self):
        report = self.report()
        for name, org in (("bo", self.org_b), ("gus", self.gamma)):
            User.objects.create_user(name, f"{name}@x.example", "pw", organization=org)
        User.objects.filter(username__in=("bo", "gus")).update(
            email="bo@beta.example", role="customer"
        )
        User.objects.filter(username="bo").update(is_active=False)
        self.assertEqual(monthly.send(report, MARCH), "")
        self.assertEqual(OutboundEmail.objects.get().to_addr, "bea@beta.example")

    def test_many_long_addresses_left_out_do_not_stop_the_rest(self):
        away = [f"{'p' * 60}{n}@{'d' * 60}.example" for n in range(19)]
        for n, address in enumerate(away):
            User.objects.create_user(
                f"away{n}", address, "pw", role="customer", organization=self.gamma
            )
        report = self.report(recipients=[*away, "bea@beta.example"])
        self.assertEqual(monthly.send(report, MARCH), "")
        self.assertEqual(OutboundEmail.objects.get().to_addr, "bea@beta.example")
        report.refresh_from_db()
        self.assertTrue(report.problem.startswith("Left out"))

    def test_one_that_fails_does_not_hold_up_the_rest(self):
        self.report(name="A")
        self.report(name="B")
        works = monthly.gather
        with (
            patch.object(
                monthly,
                "gather",
                side_effect=[RuntimeError("no"), works(self.report(enabled=False), MARCH)],
            ),
            self.assertLogs("jackil.crm", "ERROR"),
        ):
            self.assertEqual(monthly.send_due(at(4, 2)), 1)

    def test_the_next_day(self):
        report = self.report(day_of_month=5)
        self.assertEqual(monthly.next_due(report, at(4, 4)), at(4, 5, 7))
        self.assertEqual(monthly.next_due(report, at(12, 6)).date(), date(2027, 1, 5))
        report.enabled = False
        self.assertIsNone(monthly.next_due(report))


class PagesTests(ReportCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.agent)

    def form(self, **data):
        return {
            "organization": self.org_b.pk,
            "name": "Their month",
            "parts": ["tickets"],
            "charts": ["status_mix"],
            "recipients": "bo@beta.example\nbea@beta.example",
            "day_of_month": "3",
            "enabled": "on",
        } | data

    def test_make_change_see_send_and_delete(self):
        self.client.post(reverse("client_reports:create"), self.form())
        report = ClientReport.objects.get()
        self.assertEqual(report.recipients, ["bo@beta.example", "bea@beta.example"])
        self.assertEqual((report.charts, report.created_by), (["status_mix"], self.agent))
        self.assertContains(self.client.get(reverse("client_reports:list")), "Their month")
        edit = reverse("client_reports:edit", args=[report.pk])
        self.assertContains(self.client.get(edit), "bo@beta.example\nbea@beta.example")
        self.client.post(edit, self.form(name="New name"))
        page = self.client.get(reverse("client_reports:page", args=[report.pk, 2026, 2]))
        self.assertContains(page, "New name")
        self.assertContains(page, "February 2026")
        detail = reverse("client_reports:detail", args=[report.pk])
        self.assertRedirects(
            self.client.post(reverse("client_reports:send", args=[report.pk])), detail
        )
        self.assertContains(self.client.get(detail), "On its way")
        self.client.post(reverse("client_reports:delete", args=[report.pk]))
        self.assertFalse(ClientReport.objects.exists())

    def test_addresses_are_checked(self):
        other = User.objects.create_user(
            "gus", "Gus@gamma.example", "pw", role="customer", organization=self.gamma
        )
        for wrong, words in (
            ("nonsense", "Not an email address"),
            ("\n".join(f"p{n}@x.example" for n in range(21)), "At most 20"),
            (other.email.lower(), "belong to another client"),
        ):
            page = self.client.post(reverse("client_reports:create"), self.form(recipients=wrong))
            self.assertContains(page, words)
        self.assertFalse(ClientReport.objects.exists())

    def test_a_report_never_changes_to_another_client(self):
        report = self.report()
        self.made("Beta only", at(3, 1), at(3, 2))
        monthly.send(report, MARCH)
        gamma = self.person("gil", "agent", self.org_a)
        for org in (self.org_b, self.gamma):
            gamma.memberships.create(organization=org)
        self.client.force_login(gamma)
        self.client.post(
            reverse("client_reports:edit", args=[report.pk]),
            self.form(organization=self.gamma.pk, name="Changed"),
        )
        report.refresh_from_db()
        self.assertEqual((report.name, report.organization), ("Changed", self.org_b))

    def test_turning_it_on_again_does_not_send_the_day_that_was(self):
        report = self.report(enabled=False)
        self.client.post(reverse("client_reports:edit", args=[report.pk]), self.form())
        report.refresh_from_db()
        self.assertGreater(report.active_since, timezone.now() - timedelta(minutes=1))

    def test_a_month_that_has_not_been_is_not_there(self):
        report = self.report()
        for year, month in ((2999, 1), (2026, 13), (1, 1)):
            url = reverse("client_reports:page", args=[report.pk, year, month])
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_the_contacts_offered_are_those_of_the_company(self):
        for name, org in (("bo", self.org_b), ("gus", self.gamma)):
            User.objects.create_user(
                f"{name}-contact", f"{name}@x.example", "pw", role="customer", organization=org
            )
        url = reverse("client_reports:people")
        found = self.client.get(url, {"company": self.org_b.pk, "q": "contact"}).json()["users"]
        self.assertEqual([person["username"] for person in found], ["bo-contact"])
        # Gamma is a client this agent is not on the team of.
        for company in ("x", "", self.gamma.pk):
            self.assertEqual(self.client.get(url, {"company": company}).json()["users"], [])

    def test_a_client_has_no_way_in(self):
        report = self.report()
        client = User.objects.create_user(
            "cli", "cli@beta.example", "pw", role="customer", organization=self.org_b
        )
        self.client.force_login(client)
        for name, args in (("list", []), ("detail", [report.pk]), ("page", [report.pk, 2026, 1])):
            url = reverse(f"client_reports:{name}", args=args)
            self.assertEqual(self.client.get(url).status_code, 403)
