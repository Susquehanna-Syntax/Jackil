from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.tickets.models import Ticket
from config.features import enabled_features, feature_enabled


class FeatureRegistryTests(SimpleTestCase):
    def test_enabled_features_includes_installed(self):
        features = enabled_features()
        self.assertIn("sla", features)
        self.assertIn("automation", features)
        self.assertIn("customfields", features)
        self.assertIn("api", features)
        self.assertIn("reports", features)

    def test_feature_enabled_true_for_installed(self):
        self.assertIs(feature_enabled("automation"), True)

    def test_feature_enabled_false_for_unknown(self):
        self.assertIs(feature_enabled("nonexistent_feature"), False)


class PageScriptTests(TestCase):
    """The pages' inline scripts moved to static files (issue #28)."""

    def setUp(self):
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.customer)

    def test_detail_page_loads_its_script_file(self):
        self.client.force_login(self.agent)
        resp = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertContains(resp, "js/tickets-detail.js")

    def test_customer_list_loads_its_script_file(self):
        self.client.force_login(self.customer)
        resp = self.client.get(reverse("tickets:customer_tickets"))
        self.assertContains(resp, "js/tickets-customer.js")

    def test_create_page_loads_its_script_file(self):
        self.client.force_login(self.customer)
        resp = self.client.get(reverse("tickets:ticket_create"))
        self.assertContains(resp, "js/tickets-create.js")
