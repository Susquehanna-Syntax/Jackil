"""What a customer and an agent can get into, over every page and API address.

Each address is asked, as that role, for a real row of its own organization. The
tables below are the whole answer; anything else has to refuse. A new page that
forgets its role check fails here until it is fixed, or listed on purpose.
"""

from django.db import transaction
from django.urls import NoReverseMatch, reverse

from . import test_isolation as walk
from .test_isolation import LISTS, ROWS, url_names

#: Your own account and tickets, and the public help pages.
CUSTOMER = {
    "accounts:profile",
    "accounts:upload_avatar",
    "help:article",
    "help:home",
    "help:legacy",
    "help:suggest",
    "notifications:list",
    "notifications:bulk",
    "notifications:read_all",
    "portals:default",
    "portals:portal",
    "portals:portal_search",
    "portals:portal_article",
    "portals:portal_suggest",
    "tickets:attachment_download",
    "tickets:customer_tickets",
    "tickets:dashboard",
    "tickets:global_search",
    "tickets:macro_list",
    "tickets:ticket_create",
    "tickets:ticket_detail",
    "tickets:ticket_duplicates",
    "tickets:ticket_list",
    "tickets:ticket_rate",
    # Assigning is sent back unchanged, editing changes only the words; see below.
    "tickets:ticket_assign",
    "tickets:ticket_edit",
}
#: The work itself: tickets, projects, wiki, reports, items and time.
#: Never the settings, people, inboxes or CRM of the organization.
AGENT = {
    "api:ticket-attachments",
    "api:ticket-list",
    "api:ticket-messages",
    "dashboards:dashboard-list",
    "items:item_create",
    "items:item_detail",
    "items:item_edit",
    "items:item_link_host",
    "items:item_list",
    "links:links-add",
    "notifications:email",
    "projects:backlog",
    "projects:backlog_data",
    "projects:board",
    "projects:board_data",
    "projects:escalate",
    "projects:issue_comment",
    "projects:issue_create",
    "projects:issue_detail",
    "projects:issue_edit",
    "projects:issue_move",
    "projects:project_detail",
    "projects:project_list",
    "projects:reports",
    "projects:reports_data",
    "projects:sprint_complete",
    "projects:sprint_create",
    "projects:sprint_edit",
    "projects:sprint_start",
    "reports:api_index",
    "reports:report_create",
    "reports:report_page",
    "reports:reports_home",
    "tenancy:organizations",
    "tickets:activity_log",
    "tickets:audit_log",
    "tickets:saved_view_create",
    "tickets:ticket_bulk",
    "tickets:ticket_export",
    "tickets:ticket_merge",
    "tickets:ticket_parent",
    "tickets:ticket_presence",
    "tickets:ticket_split",
    "tickets:ticket_watch",
    "tickets:user_search",
    "timetracking:report",
    "timetracking:report-csv",
    "timetracking:ticket-time-add",
    "timetracking:timer-start",
    "wiki:attachment_download",
    "wiki:home",
    "wiki:page_attach",
    "wiki:page_detail",
    "wiki:page_diff",
    "wiki:page_edit",
    "wiki:page_history",
    "wiki:page_move",
    "wiki:page_new",
    "wiki:page_restore",
    "wiki:page_version",
    "wiki:preview",
    "wiki:space_detail",
    "wiki:tree",
}
#: Addresses that need more than this test has, and what guards them instead.
UNTRIED = {
    "crm:catalog_edit": "consultancy admins only; apps/crm/test_quotes.py",
    "crm:tax_rate_edit": "consultancy admins only; apps/crm/test_quotes.py",
    "links:links-remove": "agents, on things they can see; apps/links",
    "quotes:invoice": "a signed link; apps/crm/test_answers.py",
    "quotes:invoice_file": "a signed link; apps/crm/test_answers.py",
    "quotes:invoice_pay": "a signed link; apps/crm/test_stripe.py",
    "quotes:my_invoice_file": "the invoice's own contact; apps/crm/test_answers.py",
    "quotes:my_invoice_pay": "the invoice's own contact; apps/crm/test_stripe.py",
    "quotes:my_quote": "the quote's own contact; apps/crm/test_answers.py",
    "quotes:my_quote_file": "the quote's own contact; apps/crm/test_answers.py",
    "quotes:quote": "a signed link; apps/crm/test_answers.py",
    "quotes:quote_file": "a signed link; apps/crm/test_answers.py",
    "tickets:ticket_rate_link": "a signed link; apps/tickets/tests/test_csat_link.py",
    "wiki:template_delete": "admins only; apps/wiki",
    "wiki:template_edit": "admins only; apps/wiki",
}


def refused(answer):
    """Not allowed, not there for you, or sent home or to the sign-in page."""
    where = answer.headers.get("Location", "")
    return (
        answer.status_code in (403, 404, 405) or where == "/" or where.startswith("/accounts/login")
    )


class RoleTests(walk.IsolationTests):
    # Only the rows of the walk are wanted here, not its tests.
    test_every_url_is_classified = None
    test_another_organizations_row_is_404 = None
    test_lists_leave_out_another_organizations_rows = None
    test_a_made_up_id_is_404_as_well = None

    def reachable(self, person):
        self.client.raise_request_exception = False
        found, self.untried = set(), set()
        for name in url_names():
            args = (
                ROWS[name](self) if name in ROWS else LISTS[name][0](self) if name in LISTS else []
            )
            try:
                url = reverse(name, args=args)
            except NoReverseMatch:
                self.untried.add(name)
                continue
            self.client.force_login(person)  # one of the addresses signs out
            with transaction.atomic():
                answer = self.client.post(url, {})
                transaction.set_rollback(True)
            if not refused(answer):
                found.add(name)
        return found

    def test_a_customer(self):
        self.assertEqual(self.reachable(self.theirs.created_by), CUSTOMER)
        self.assertEqual(self.untried, set(UNTRIED))

    def test_an_agent(self):
        self.assertEqual(self.reachable(self.person("ann", "agent", self.org_b)), CUSTOMER | AGENT)

    def test_a_customer_only_rewords_their_own_ticket(self):
        customer = self.person("asker", "customer", self.org_b)
        ticket = self.ticket(self.org_b)
        rows = type(ticket).objects.filter(pk=ticket.pk)
        body = {
            "title": "Reworded",
            "priority": "urgent",
            "status": "closed",
            "user_id": self.admin_b.pk,
        }
        kept = ("priority", "status", "assigned_to_id")
        before = rows.values(*kept).get()
        self.client.force_login(customer)
        self.client.post(reverse("tickets:ticket_edit", args=[ticket.pk]), body)
        self.assertEqual(rows.get().title, ticket.title)  # somebody else's

        rows.update(created_by=customer)
        for name in ("tickets:ticket_assign", "tickets:ticket_edit"):
            self.client.post(reverse(name, args=[ticket.pk]), body)
        self.assertEqual(rows.get().title, "Reworded")
        self.assertEqual(rows.values(*kept).get(), before)
