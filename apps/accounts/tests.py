import re

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from apps.accounts.models import User


def _sidebar_signout(client):
    """Signs out through the sidebar control, using the token that form carries."""
    html = client.get(reverse("tickets:dashboard")).content.decode()
    token = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', html).group(1)
    return client.post(reverse("accounts:logout"), {"csrfmiddlewaretoken": token})


class UserLogoutTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("aria", "aria@x.com", "password123", role="agent")
        self.client = Client(SERVER_NAME="localhost")
        self.client.force_login(self.user)

    def _signed_in(self):
        return "_auth_user_id" in self.client.session._session

    def test_sidebar_signout_is_a_form_posting_with_a_token(self):
        html = self.client.get(reverse("tickets:dashboard")).content.decode()
        control = re.search(
            r'<form method="post"[^>]*action="'
            + reverse("accounts:logout")
            + r'"[^>]*>(.*?)</form>',
            html,
            re.S,
        )
        self.assertIsNotNone(control, "the sidebar signs out with a form posting to logout")
        self.assertIn("csrfmiddlewaretoken", control.group(1))
        self.assertIn('class="sidebar-icon sidebar-signout"', control.group(1))

    def test_get_does_not_end_the_session(self):
        res = self.client.get(reverse("accounts:logout"))
        self.assertEqual(res.status_code, 405)
        self.assertTrue(self._signed_in())

    def test_post_ends_the_session_and_lands_on_login(self):
        res = _sidebar_signout(self.client)
        self.assertEqual(res.status_code, 302)
        self.assertEqual(res["Location"], reverse("accounts:login"))
        self.assertFalse(self._signed_in())


class AvatarUploadTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("aria", "aria@x.com", "password123", role="agent")
        self.client = Client(SERVER_NAME="localhost")
        self.client.force_login(self.user)

    def _img(self, size=64, name="pic.png", content_type="image/png"):
        return SimpleUploadedFile(name, b"\x89PNG" + b"0" * size, content_type=content_type)

    def test_upload_sets_data_uri(self):
        self.client.post("/accounts/profile/avatar/", {"avatar": self._img()})
        self.user.refresh_from_db()
        self.assertTrue(self.user.avatar.startswith("data:image/png;base64,"))

    def test_upload_rejects_non_image(self):
        f = SimpleUploadedFile("notes.txt", b"hello", content_type="text/plain")
        self.client.post("/accounts/profile/avatar/", {"avatar": f})
        self.user.refresh_from_db()
        self.assertEqual(self.user.avatar, "")

    def test_upload_rejects_oversize(self):
        big = SimpleUploadedFile(
            "big.png", b"\x89PNG" + b"0" * (2 * 1024 * 1024 + 10), content_type="image/png"
        )
        self.client.post("/accounts/profile/avatar/", {"avatar": big})
        self.user.refresh_from_db()
        self.assertEqual(self.user.avatar, "")

    def test_remove_avatar(self):
        self.user.avatar = "data:image/png;base64,AAAA"
        self.user.save()
        self.client.post("/accounts/profile/avatar/", {"remove": "1"})
        self.user.refresh_from_db()
        self.assertEqual(self.user.avatar, "")

    def test_upload_requires_login(self):
        self.client.logout()
        r = self.client.post("/accounts/profile/avatar/", {"avatar": self._img()})
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r["Location"])
