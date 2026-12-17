"""Both ticket lists page instead of stopping at 50 (issue #21)."""

from html.parser import HTMLParser

from django.test import TestCase

from apps.accounts.models import User
from apps.tickets.models import Ticket
from apps.tickets.views import TICKETS_PER_PAGE


class PagingTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user("aria", "aria@x.com", "pw", role="agent")
        self.customer = User.objects.create_user("boa", "boa@x.com", "pw", role="customer")

    def make_tickets(self, count, creator):
        """Tickets newest-first, so index 0 is the one a list shows first."""
        tickets = [
            Ticket.objects.create(title=f"Ticket {i}", description="", created_by=creator)
            for i in range(count)
        ]
        return list(reversed(tickets))

    def rows(self, body):
        return body.count('class="ticket-list-item"')


class StaffListPagingTests(PagingTests):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.agent)
        self.tickets = self.make_tickets(TICKETS_PER_PAGE * 2 + 3, self.agent)

    def test_first_page_is_capped_at_the_page_size(self):
        body = self.client.get("/tickets/").content.decode()
        self.assertEqual(self.rows(body), TICKETS_PER_PAGE)

    def test_later_pages_are_reachable(self):
        body = self.client.get("/tickets/?page=3").content.decode()
        self.assertEqual(self.rows(body), 3)
        for ticket in self.tickets[2 * TICKETS_PER_PAGE :]:
            self.assertIn(ticket.title, body)

    def test_page_past_the_end_shows_the_last_page(self):
        response = self.client.get("/tickets/?page=99")
        body = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.rows(body), 3)
        self.assertIn("Page 3 of 3", body)

    def test_non_numeric_page_falls_back_to_the_first_page(self):
        body = self.client.get("/tickets/?page=abc").content.decode()
        self.assertEqual(self.rows(body), TICKETS_PER_PAGE)
        for ticket in self.tickets[:TICKETS_PER_PAGE]:
            self.assertIn(ticket.title, body)

    def test_total_count_and_pager_are_shown(self):
        body = self.client.get("/tickets/").content.decode()
        self.assertIn(f"{len(self.tickets)} tickets", body)
        self.assertIn("Page 1 of 3", body)
        self.assertIn("Showing 1&ndash;50 of 103", body)

    def test_pager_links_keep_the_current_filters(self):
        Ticket.objects.update(status="open")
        body = self.client.get("/tickets/?status=open&page=2").content.decode()
        self.assertIn('href="?status=open&amp;page=1"', body)
        self.assertIn('href="?status=open&amp;page=3"', body)

    def test_pager_links_without_filters(self):
        body = self.client.get("/tickets/").content.decode()
        self.assertIn('href="?page=2"', body)

    def test_partial_results_carry_the_pager_for_the_live_filter(self):
        body = self.client.get("/tickets/?partial=1").content.decode()
        self.assertNotIn("<html", body)
        self.assertIn("Page 1 of 3", body)

    def test_pager_links_in_a_live_filter_fragment_are_full_pages(self):
        """The live filter copies the fragment into the page, so its links are
        clicked as ordinary navigation and must not ask for a fragment."""
        Ticket.objects.update(status="open")
        body = self.client.get("/tickets/?status=open&partial=1&page=2").content.decode()
        self.assertIn('href="?status=open&amp;page=1"', body)
        self.assertNotIn("partial=1", body)

    def test_pager_is_inside_the_live_results_the_filter_swaps(self):
        """jackil-filter.js replaces only [data-live-results]; a pager outside
        it would keep the old page's links after filtering."""
        body = self.client.get("/tickets/?partial=1").content.decode()

        class Depth(HTMLParser):
            def __init__(self):
                super().__init__()
                self.stack, self.pager_inside = [], None

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == "div":
                    self.stack.append("data-live-results" in attrs)
                    if attrs.get("class") == "pager":
                        self.pager_inside = any(self.stack[:-1])

            def handle_endtag(self, tag):
                if tag == "div" and self.stack:
                    self.stack.pop()

        parser = Depth()
        parser.feed(body)
        self.assertTrue(parser.pager_inside)


class CustomerListPagingTests(PagingTests):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.customer)
        self.tickets = self.make_tickets(TICKETS_PER_PAGE + 2, self.customer)

    def test_own_list_is_capped_at_the_page_size(self):
        body = self.client.get("/my-tickets/").content.decode()
        self.assertEqual(self.rows(body), TICKETS_PER_PAGE)

    def test_second_page_of_own_tickets(self):
        body = self.client.get("/my-tickets/?page=2").content.decode()
        self.assertEqual(self.rows(body), 2)
        for ticket in self.tickets[TICKETS_PER_PAGE:]:
            self.assertIn(ticket.title, body)

    def test_total_count_and_pager_are_shown(self):
        body = self.client.get("/my-tickets/").content.decode()
        self.assertIn(f"{len(self.tickets)} tickets", body)
        self.assertIn("Page 1 of 2", body)
        self.assertIn('href="?page=2"', body)

    def test_a_customer_redirected_to_the_staff_list_pages_too(self):
        PagingTests.make_tickets(self, TICKETS_PER_PAGE + 5, self.agent)
        self.client.force_login(self.agent)
        body = self.client.get("/tickets/").content.decode()
        self.assertEqual(self.rows(body), TICKETS_PER_PAGE)
