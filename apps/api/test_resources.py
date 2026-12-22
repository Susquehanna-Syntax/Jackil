import json
import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from apps.accounts.models import Department, User
from apps.items.models import Item, ItemKind
from apps.tenancy.models import Organization
from apps.tickets.models import Attachment, Ticket
from apps.wiki.models import Page, Space


@override_settings(MEDIA_ROOT=tempfile.mkdtemp())
class ResourceTests(TestCase):
    def setUp(self):
        self.agent = self.person("agent", "agent")
        self.admin = self.person("boss", "admin")
        self.customer = self.person("cust", "customer")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.customer)
        self.client.force_login(self.agent)

    def person(self, name, role, **extra):
        return User.objects.create_user(name, f"{name}@x.com", "p", role=role, **extra)

    def rows(self, path):
        response = self.client.get(f"/api/v1/{path}")
        self.assertEqual(response.status_code, 200)
        return response.json()["results"]

    def patch(self, **data):
        url = f"/api/v1/tickets/{self.ticket.pk}/"
        response = self.client.patch(url, json.dumps(data), content_type="application/json")
        self.assertEqual(response.status_code, 200, response.content)
        self.ticket.refresh_from_db()

    def upload(self, *names, size=3, **data):
        files = [SimpleUploadedFile(name, b"x" * size) for name in names]
        url = f"/api/v1/tickets/{self.ticket.pk}/attachments/"
        return self.client.post(url, {"files": files, **data})

    def test_user_list_hides_email_from_agents(self):
        self.person("gone", "agent", is_active=False)
        rows = self.rows("users/")
        self.assertEqual([row["username"] for row in rows], ["agent", "boss", "cust"])
        self.assertNotIn("x.com", str(rows))
        self.client.force_login(self.admin)
        self.assertEqual(self.rows("users/")[0]["email"], "agent@x.com")

    def test_departments_list_staff_only(self):
        Department.objects.create(name="Payroll")
        self.assertIn("Payroll", [row["name"] for row in self.rows("departments/")])
        self.client.force_login(self.customer)
        for path in ("departments/", "users/", "kb/articles/", "items/"):
            self.assertEqual(self.client.get(f"/api/v1/{path}").status_code, 403)

    def test_the_lists_are_read_only(self):
        self.client.force_login(self.admin)
        for path in ("departments/", "users/", "kb/articles/", "items/"):
            self.assertEqual(self.client.post(f"/api/v1/{path}", {}).status_code, 405)

    def test_kb_list_only_published(self):
        space = Space.objects.create(name="Guides")
        inside = Page.objects.create(space=space, title="Root passwords")
        page = Page.objects.create(space=space, title="VPN", is_published_to_help_center=True)
        found = {row["id"]: row for row in self.rows("kb/articles/")}
        self.assertNotIn(inside.pk, found)
        self.assertTrue(found[page.pk]["url"].endswith(f"/{page.slug}/"), found[page.pk]["url"])
        answer = self.client.get(f"/api/v1/kb/articles/{inside.pk}/")
        self.assertEqual(answer.status_code, 404)

    def test_items_filter_by_kind(self):
        for name in ("Badge", "Van"):
            Item.objects.create(name=f"{name} 1", kind=ItemKind.objects.create(name=name))
        self.assertEqual(len(self.rows("items/")), 2)
        self.assertEqual([row["name"] for row in self.rows("items/?kind=van")], ["Van 1"])

    def test_patch_status_emits_status_event(self):
        self.patch(status="resolved", title="New")
        self.assertEqual((self.ticket.status, self.ticket.title), ("resolved", "New"))
        self.assertIsNotNone(self.ticket.closed_at)
        event = self.ticket.events.get(kind="status")
        self.assertEqual((event.actor, event.new_value), (self.agent, "resolved"))

    def test_patch_priority_uses_service(self):
        before = self.ticket.resolution_due
        self.patch(priority="critical")
        self.assertNotEqual(self.ticket.resolution_due, before)
        self.assertTrue(self.ticket.events.filter(kind="priority").exists())

    def test_a_ticket_created_closed_says_when(self):
        data = {"title": "Old", "description": "D", "status": "closed"}
        self.client.post("/api/v1/tickets/", json.dumps(data), content_type="application/json")
        self.assertIsNotNone(Ticket.objects.get(title="Old").closed_at)

    def test_an_upload_is_a_note_unless_asked(self):
        response = self.upload("a.txt", "b.txt")
        self.assertEqual(response.status_code, 201)
        self.assertEqual((response.json()["kind"], response.json()["is_public"]), ("note", False))
        listed = self.client.get(f"/api/v1/tickets/{self.ticket.pk}/messages/").json()[-1]
        self.assertEqual([file["name"] for file in listed["attachments"]], ["a.txt", "b.txt"])
        self.assertTrue(self.upload("c.txt", kind="reply", body="Here").json()["is_public"])
        self.assertEqual(self.upload().status_code, 400)

    def test_attachment_upload_respects_size_limit(self):
        with override_settings(MAX_ATTACHMENT_SIZE=2):
            self.assertEqual(self.upload("a.txt", size=3).status_code, 413)
        self.assertFalse(Attachment.objects.exists())
        self.assertFalse(self.ticket.messages.filter(kind="note").exists())

    def test_attachment_download_checks_permission(self):
        pk = self.upload("a.txt").json()["attachments"][0]["id"]
        response = self.client.get(f"/api/v1/attachments/{pk}/")
        self.assertEqual(b"".join(response.streaming_content), b"xxx")
        self.assertIn("attachment", response["Content-Disposition"])
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(f"/api/v1/attachments/{pk}/").status_code, 403)
        beta = Organization.objects.create(name="Beta", slug="beta")
        self.client.force_login(self.person("eve", "admin", organization=beta))
        self.assertEqual(self.client.get(f"/api/v1/attachments/{pk}/").status_code, 404)
        self.assertEqual(self.upload("b.txt").status_code, 404)
