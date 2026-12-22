import re
import time
from unittest.mock import patch

from django.core import signing
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.inbox.models import Inbox, OutboundEmail
from apps.tenancy.models import Organization
from apps.tickets.csat_links import make_rating_token, rating_links, read_rating_token
from apps.tickets.models import Ticket, TicketRating
from apps.tickets.services import change_status_and_priority


class CSATLinkTests(TestCase):
    def setUp(self):
        self.requester = User.objects.create_user(
            "requester", "requester@example.com", "pw", role="customer"
        )
        self.ticket = Ticket.objects.create(
            title="Printer on fire",
            description="It burns",
            created_by=self.requester,
            requester_email=self.requester.email,
            status="resolved",
        )
        feature = patch("apps.licensing.service.has_feature", return_value=True)
        feature.start()
        self.addCleanup(feature.stop)

    def url(self, score=5, ticket=None):
        ticket = ticket or self.ticket
        return reverse("tickets:ticket_rate_link", args=[make_rating_token(ticket, score)])

    def test_get_shows_confirm_and_stores_nothing(self):
        response = self.client.get(self.url(score=4))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Send rating")
        self.assertContains(response, "4 out of 5")
        self.assertFalse(TicketRating.objects.filter(ticket=self.ticket).exists())

    def test_post_records_rating_without_login(self):
        response = self.client.post(self.url(score=5))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Thank you")
        rating = TicketRating.objects.get(ticket=self.ticket)
        self.assertEqual(rating.score, 5)
        self.assertEqual(rating.created_by, self.requester)
        self.assertEqual(rating.organization, self.ticket.organization)

    def test_tampered_token_rejected(self):
        token = make_rating_token(self.ticket, 5)
        tampered = token[:-1] + ("A" if token[-1] != "A" else "B")

        response = self.client.get(reverse("tickets:ticket_rate_link", args=[tampered]))

        self.assertContains(response, "not valid any more", status_code=400)
        self.assertFalse(TicketRating.objects.filter(ticket=self.ticket).exists())

    def test_expired_token_rejected(self):
        # Backdate the timestamp used by Django's TimestampSigner by 31 days.
        with patch("django.core.signing.time.time", return_value=time.time() - 31 * 86400):
            token = make_rating_token(self.ticket, 5)

        with self.assertRaises(signing.SignatureExpired):
            read_rating_token(token)
        response = self.client.get(reverse("tickets:ticket_rate_link", args=[token]))
        self.assertContains(response, "not valid any more", status_code=400)
        self.assertFalse(TicketRating.objects.filter(ticket=self.ticket).exists())

    def test_reopened_ticket_does_not_rate(self):
        self.ticket.status = "open"
        self.ticket.save(update_fields=["status"])
        url = self.url()

        get_response = self.client.get(url)
        post_response = self.client.post(url)

        for response in (get_response, post_response):
            self.assertEqual(response.status_code, 200)
            self.assertContains(
                response,
                "This ticket is open again",
            )
        self.assertFalse(TicketRating.objects.filter(ticket=self.ticket).exists())

    def test_csat_off_stores_nothing(self):
        url = self.url()
        with patch(
            "apps.licensing.service.has_feature",
            side_effect=lambda slug: slug != "csat",
        ):
            get_response = self.client.get(url)
            post_response = self.client.post(url)

        for response in (get_response, post_response):
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, "Ratings are not being collected.")
        self.assertFalse(TicketRating.objects.filter(ticket=self.ticket).exists())

    def resolve(self, organization):
        """The body of the email that says so."""
        Inbox.objects.create(
            name=organization.name,
            email_address=f"help@{organization.slug}.example",
            organization=organization,
            is_default=True,
            active=True,
        )
        agent = User.objects.create_user(f"agent-{organization.slug}", role="agent")
        ticket = Ticket.objects.create(
            title="Slow",
            description="D",
            created_by=self.requester,
            requester_email=self.requester.email,
            organization=organization,
        )
        change_status_and_priority(ticket, agent, status="resolved")
        return ticket, OutboundEmail.objects.latest("pk").body

    def test_the_resolved_email_has_a_link_for_each_score(self):
        _, body = self.resolve(Organization.default())
        tokens = re.findall(r"(?m)^\d: https?://\S+/tickets/rate-link/([^/\s]+)/$", body)
        self.assertEqual([read_rating_token(token)[1] for token in tokens], [1, 2, 3, 4, 5])
        with patch("apps.licensing.service.has_feature", side_effect=lambda slug: slug != "csat"):
            _, body = self.resolve(Organization.objects.create(name="Off", slug="off"))
        self.assertNotIn("rate-link", body)

    def test_it_works_at_the_organizations_own_address_whoever_is_signed_in(self):
        beta = Organization.objects.create(name="Beta", slug="beta")
        ticket, body = self.resolve(beta)
        path = re.search(r"(?m)^5: https?://[^/]+(/o/beta/\S+)$", body)[1]
        self.client.force_login(self.requester)
        for method in (self.client.get, self.client.post):
            self.assertEqual(method(path).status_code, 200)
        # Nothing else there opens up, and they are still signed in at home.
        self.assertEqual(self.client.get(f"/o/beta/tickets/{ticket.pk}/").status_code, 404)
        self.assertEqual(self.client.get("/o/beta/no-such-page/").status_code, 404)
        self.assertEqual(self.client.get(reverse("accounts:profile")).status_code, 200)
        self.assertEqual(ticket.rating.score, 5)
        self.assertEqual(ticket.rating.organization, beta)
        beta.custom_domain = "help.beta.example"
        beta.save()
        ticket.refresh_from_db()
        self.assertTrue(rating_links(ticket)[0][1].startswith("https://help.beta.example/tickets/"))
