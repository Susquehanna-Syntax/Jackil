from django.test import Client, TestCase

from apps.accounts.models import User
from apps.tickets.models import SavedView


class SavedViewPermissionTests(TestCase):
    """Saved views are a staff feature; only admins may share one."""

    def setUp(self):
        self.agent = User.objects.create_user(
            username="agent_a", email="a@t.com", password="p", role="agent"
        )
        self.admin = User.objects.create_user(
            username="admin_a", email="ad@t.com", password="p", role="admin"
        )
        self.customer = User.objects.create_user(
            username="cust_a", email="c@t.com", password="p", role="customer"
        )
        self.client = Client(SERVER_NAME="localhost")

    def test_customer_cannot_create_a_view(self):
        self.client.force_login(self.customer)
        r = self.client.post(
            "/tickets/views/save/",
            {"name": "Customer view", "query": "status=open", "is_shared": "on"},
        )
        self.assertEqual(r.status_code, 403)
        self.assertFalse(SavedView.objects.exists())

    def test_agent_creates_a_private_view_even_when_sharing_is_requested(self):
        self.client.force_login(self.agent)
        r = self.client.post(
            "/tickets/views/save/",
            {"name": "Agent view", "query": "status=open", "is_shared": "on"},
        )
        self.assertEqual(r.status_code, 302)
        v = SavedView.objects.get(name="Agent view")
        self.assertFalse(v.is_shared)

    def test_admin_creates_a_shared_view(self):
        self.client.force_login(self.admin)
        r = self.client.post(
            "/tickets/views/save/",
            {"name": "Admin view", "query": "status=open", "is_shared": "on"},
        )
        self.assertEqual(r.status_code, 302)
        v = SavedView.objects.get(name="Admin view")
        self.assertTrue(v.is_shared)

    def test_customer_cannot_delete_a_view(self):
        self.client.force_login(self.customer)
        v = SavedView.objects.create(name="Del me", owner=self.agent, query="")
        r = self.client.post(f"/tickets/views/{v.pk}/delete/")
        self.assertEqual(r.status_code, 403)
        self.assertTrue(SavedView.objects.filter(pk=v.pk).exists())

    def test_shared_view_survives_a_non_admin_delete(self):
        shared = SavedView.objects.create(name="Shared", owner=self.agent, query="", is_shared=True)
        self.client.force_login(self.agent)
        r = self.client.post(f"/tickets/views/{shared.pk}/delete/")
        self.assertIn(r.status_code, (403, 404))
        self.assertTrue(SavedView.objects.filter(pk=shared.pk).exists())

        other_agent = User.objects.create_user(
            username="agent_b", email="b@t.com", password="p", role="agent"
        )
        self.client.force_login(other_agent)
        r = self.client.post(f"/tickets/views/{shared.pk}/delete/")
        self.assertIn(r.status_code, (403, 404))
        self.assertTrue(SavedView.objects.filter(pk=shared.pk).exists())

        self.client.force_login(self.admin)
        r = self.client.post(f"/tickets/views/{shared.pk}/delete/")
        self.assertEqual(r.status_code, 302)
        self.assertFalse(SavedView.objects.filter(pk=shared.pk).exists())

    def test_agent_still_deletes_own_private_view(self):
        self.client.force_login(self.agent)
        v = SavedView.objects.create(name="Mine", owner=self.agent, query="")
        r = self.client.post(f"/tickets/views/{v.pk}/delete/")
        self.assertEqual(r.status_code, 302)
        self.assertFalse(SavedView.objects.filter(pk=v.pk).exists())
