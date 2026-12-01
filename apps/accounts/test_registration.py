from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import User


def _form(**over):
    data = {
        "username": "newbie",
        "email": "newbie@ex.com",
        "first_name": "New",
        "last_name": "Bie",
        "password": "a-long-unusual-passphrase-91",
        "password_confirm": "a-long-unusual-passphrase-91",
    }
    data.update(over)
    return data


class RegistrationOffByDefault(TestCase):
    def test_register_page_is_404(self):
        self.assertEqual(self.client.get(reverse("accounts:register")).status_code, 404)
        self.client.post(reverse("accounts:register"), _form())
        self.assertFalse(User.objects.filter(username="newbie").exists())

    def test_login_page_hides_register_link(self):
        page = self.client.get(reverse("accounts:login")).content.decode()
        self.assertNotIn(reverse("accounts:register"), page)


@override_settings(ALLOW_REGISTRATION=True)
class RegistrationWhenEnabled(TestCase):
    def test_valid_registration_creates_customer(self):
        self.client.post(reverse("accounts:register"), _form())
        user = User.objects.get(username="newbie")
        self.assertEqual(user.role, "customer")
        self.assertEqual(user.email, "newbie@ex.com")

    def test_login_page_shows_register_link(self):
        page = self.client.get(reverse("accounts:login")).content.decode()
        self.assertIn(reverse("accounts:register"), page)

    def test_email_already_in_use_is_refused(self):
        User.objects.create_user("victim", "Victim@Corp.com", "x")
        self.client.post(reverse("accounts:register"), _form(email="victim@corp.com"))
        self.assertFalse(User.objects.filter(username="newbie").exists())

    def test_weak_password_is_refused(self):
        self.client.post(
            reverse("accounts:register"), _form(password="123", password_confirm="123")
        )
        self.assertFalse(User.objects.filter(username="newbie").exists())

    def test_email_is_required(self):
        self.client.post(reverse("accounts:register"), _form(email=""))
        self.assertFalse(User.objects.filter(username="newbie").exists())


class ProfileEmailChange(TestCase):
    def setUp(self):
        self.victim = User.objects.create_user("victim", "Victim@Corp.com", "x")
        self.user = User.objects.create_user("cust", "cust@ex.com", "x")
        self.client.force_login(self.user)

    def _post(self, email):
        return self.client.post(
            reverse("accounts:profile"),
            {"first_name": "C", "last_name": "U", "email": email, "phone": ""},
        )

    def test_cannot_take_an_address_in_use(self):
        self._post("victim@corp.com")
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "cust@ex.com")

    def test_can_keep_own_address_with_new_case(self):
        self._post("CUST@ex.com")
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "CUST@ex.com")

    def test_can_change_to_a_free_address(self):
        self._post("new@ex.com")
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "new@ex.com")
