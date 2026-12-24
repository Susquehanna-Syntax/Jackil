from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import User

SEARCH_URL = reverse("tickets:user_search")


class UserSearchAccessTests(TestCase):
    """The assignee picker directory is staff-only."""

    @classmethod
    def setUpTestData(cls):
        cls.agent = User.objects.create_user(
            username="ada",
            email="ada@staff.test",
            password="x",
            role="agent",
            first_name="Ada",
            last_name="Lovelace",
            department="Support",
        )
        cls.admin = User.objects.create_user(
            username="grace", email="grace@staff.test", password="x", role="admin"
        )
        cls.customer = User.objects.create_user(
            username="carol", email="carol@customer.test", password="x", role="customer"
        )

    def test_anonymous_is_sent_to_sign_in(self):
        response = self.client.get(SEARCH_URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response.url)

    def test_customer_gets_403(self):
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(SEARCH_URL).status_code, 403)

    def test_customer_query_params_do_not_bypass_the_check(self):
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(SEARCH_URL, {"q": "ada"}).status_code, 403)

    def test_agent_searches_by_name_and_gets_staff_fields(self):
        self.client.force_login(self.agent)
        response = self.client.get(SEARCH_URL, {"q": "lovelace"})
        self.assertEqual(response.status_code, 200)
        users = response.json()["users"]
        self.assertEqual(len(users), 1)
        self.assertEqual(
            users[0],
            {
                "pk": self.agent.pk,
                "username": "ada",
                "first_name": "Ada",
                "last_name": "Lovelace",
                "email": "ada@staff.test",
                "role": "agent",
                "department": "Support",
                "avatar_color": "lavender",
            },
        )

    def test_admin_searches_by_email(self):
        self.client.force_login(self.admin)
        response = self.client.get(SEARCH_URL, {"q": "ada@"})
        self.assertEqual([u["pk"] for u in response.json()["users"]], [self.agent.pk])

    def test_empty_query_returns_all_staff_and_no_customers(self):
        self.client.force_login(self.admin)
        pks = [u["pk"] for u in self.client.get(SEARCH_URL).json()["users"]]
        self.assertCountEqual(pks, [self.agent.pk, self.admin.pk])
