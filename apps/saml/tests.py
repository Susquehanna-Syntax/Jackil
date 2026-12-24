"""SAML sign-in: the gates, the flow, and provisioning.

Hermetic — no IdP anywhere; OneLogin_Saml2_Auth is a fake whose methods
return what each test needs. The metadata test uses the real settings
builder because it produces our own XML offline."""

from datetime import timedelta
from unittest import mock

from django.db import transaction
from django.http import HttpResponse
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.imports.models import ExternalRecord
from apps.mfa.views import PENDING_KEY
from apps.saml import service, views
from apps.saml.models import ENTRA_OBJECT_ID, SamlConfig, SamlIdentity, SamlUsedRequest

# OneLogin's settings validator rejects a single-label host, so the tests use
# "localhost" — the same host the accounts tests use.
HOST = "http://localhost"


def business_on():
    patcher = mock.patch("apps.licensing.service.has_feature", side_effect=lambda slug: True)
    patcher.start()
    return patcher


def configure(**overrides):
    cfg = SamlConfig.get_solo()
    cfg.enabled = True
    cfg.idp_entity_id = "https://idp.example.com/"
    cfg.idp_sso_url = "https://idp.example.com/sso"
    cfg.idp_x509_cert = (
        "-----BEGIN CERTIFICATE-----\nMIICertificateBODY\nwith newlines\n-----END CERTIFICATE-----"
    )
    for field, value in overrides.items():
        setattr(cfg, field, value)
    cfg.save()
    return cfg


class SamlTestCase(TestCase):
    def setUp(self):
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(reset_fake_auth)
        # OneLogin's settings validator rejects a single-label host such as
        # "testserver", so the tests run against "localhost" like accounts'.
        self.client = Client(SERVER_NAME="localhost")


class FakeAuth:
    """The one IdP an SSO test is allowed to talk to."""

    url = "https://idp.example.com/sso?SAMLRequest=abc"
    errors: list[str] = []
    reason = ""
    authenticated = True
    name_id = "alice@example.com"
    attributes: dict[str, list[str]] = {}

    def __init__(self, request_data, settings):
        self.request_data = request_data
        self.settings = settings

    request_id = "ONELOGIN_test-request"
    seen_request_id = None

    def login(self, return_to=None):
        self.return_to = return_to
        FakeAuth.last_return_to = return_to
        return self.url

    def get_last_request_id(self):
        return self.request_id

    def process_response(self, request_id=None):
        FakeAuth.seen_request_id = request_id

    def get_errors(self):
        return list(self.errors)

    def get_last_error_reason(self):
        return self.reason

    def is_authenticated(self):
        return self.authenticated

    def get_nameid(self):
        return self.name_id

    def get_attributes(self):
        return dict(self.attributes)


def reset_fake_auth():
    FakeAuth.errors = []
    FakeAuth.reason = ""
    FakeAuth.authenticated = True
    FakeAuth.name_id = "alice@example.com"
    FakeAuth.attributes = {}
    FakeAuth.seen_request_id = None


def _signed_pending_id(request_id=None):
    """The pending-id cookie a sign-in start sets, signed by the real code path.
    ``request_id`` replaces the id inside it — only Django mints those, so a test
    that needs one this server never issued borrows the same signer."""
    response = HttpResponse()
    views._offer_request_id(response, FakeAuth.request_id if request_id is None else request_id)
    return response.cookies[views.REQUEST_COOKIE].value


def _tampered_pending_id():
    """That cookie with its signature broken: as close to a browser's invention
    as a test can get without the server's signing key."""
    good = _signed_pending_id()
    _, _, signature = good.rpartition(".")
    return good[: -len(signature)] + ("A" if signature[-1] != "A" else "B")


def _idp_post(pending_id, **post):
    """The answer the IdP hands the browser to post back to us: a request of the
    IdP's own making, carrying the pending-id cookie and nothing else. Above all
    no session cookie — SameSite=Lax keeps that one home on a request from
    another site, which is the whole of the issue."""
    client = Client(SERVER_NAME="localhost")
    if pending_id is not None:
        client.cookies[views.REQUEST_COOKIE] = pending_id
    return client.post(reverse("saml-acs"), {"SAMLResponse": "x", **post})


class SamlRouteTests(SamlTestCase):
    def test_saml_routes_404_without_business_or_config(self):
        configure()  # config is ready; the licence decides
        for url in ("saml-login", "saml-metadata"):
            self.assertEqual(self.client.get(reverse(url)).status_code, 404)
        self.assertEqual(self.client.post(reverse("saml-acs"), {}).status_code, 404)

        business_on()
        SamlConfig.objects.filter(pk=1).update(enabled=False)
        self.assertFalse(service.active())
        for url in ("saml-login", "saml-metadata"):
            self.assertEqual(self.client.get(reverse(url)).status_code, 404)
        self.assertEqual(self.client.post(reverse("saml-acs"), {}).status_code, 404)


class LoginStartTests(SamlTestCase):
    def setUp(self):
        super().setUp()
        business_on()
        configure()
        mock.patch("apps.saml.views.OneLogin_Saml2_Auth", FakeAuth).start()

    def _session_next(self, response):
        # The request's own session: the client cookie jar still carries the
        # store from before this view ran.
        return views._NEXT_SESSION_KEY in response.wsgi_request.session

    def test_login_redirects_to_the_idp_and_keeps_a_safe_next_only(self):
        first = self.client.get(reverse("saml-login"), {"next": "/tickets/7/"})
        self.assertRedirects(first, FakeAuth.url, fetch_redirect_response=False)
        self.assertTrue(self._session_next(first))

        fresh = Client(SERVER_NAME="localhost")
        evil = fresh.get(reverse("saml-login"), {"next": "https://evil.example/x"})
        self.assertRedirects(evil, FakeAuth.url, fetch_redirect_response=False)
        self.assertFalse(self._session_next(evil))
        # Nor is the unsafe address handed to the IdP as the RelayState.
        self.assertIsNone(FakeAuth.last_return_to)

    def test_login_hands_the_request_id_over_in_a_cross_site_cookie(self):
        response = self.client.get(reverse("saml-login"))

        cookie = response.cookies[views.REQUEST_COOKIE]
        # None, not Lax: the IdP posts its answer cross-site, where a Lax cookie
        # stays home — which is what made every sign-in look unsolicited.
        self.assertEqual(cookie["samesite"], "None")
        self.assertTrue(cookie["secure"])
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["max-age"], views._REQUEST_TTL)


class AcsTests(SamlTestCase):
    def setUp(self):
        super().setUp()
        business_on()
        configure()
        mock.patch("apps.saml.views.OneLogin_Saml2_Auth", FakeAuth).start()
        # Most ACS tests answer a sign-in this browser started on the same site.
        session = self.client.session
        session[views._REQUEST_SESSION_KEY] = FakeAuth.request_id
        session.save()

    def test_acs_signs_in_with_the_pending_id_cookie_and_no_session(self):
        alice = User.objects.create_user("alice")
        SamlIdentity.objects.create(user=alice, name_id="alice@example.com")

        # The issue's repro: the answer comes from another site, so it carries the
        # SameSite=None pending-id cookie and no session one. There used to be
        # nothing to check the assertion against, and every sign-in ended at
        # ?saml=failed.
        response = _idp_post(_signed_pending_id())

        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertEqual(FakeAuth.seen_request_id, FakeAuth.request_id)

    def test_acs_refuses_a_pending_id_this_server_never_signed(self):
        alice = User.objects.create_user("alice")
        SamlIdentity.objects.create(user=alice, name_id="alice@example.com")

        response = _idp_post(_tampered_pending_id())

        self.assertRedirects(response, "/login/?saml=failed", fetch_redirect_response=False)
        # Nothing to check the assertion against, so it is never looked at.
        self.assertIsNone(FakeAuth.seen_request_id)

    def test_acs_refuses_an_answer_with_no_pending_id_at_all(self):
        alice = User.objects.create_user("alice")
        SamlIdentity.objects.create(user=alice, name_id="alice@example.com")

        response = _idp_post(None)  # a browser that never asked to sign in

        self.assertRedirects(response, "/login/?saml=failed", fetch_redirect_response=False)
        self.assertIsNone(FakeAuth.seen_request_id)

    def test_acs_uses_up_the_pending_id_so_an_answer_cannot_be_replayed(self):
        alice = User.objects.create_user("alice")
        SamlIdentity.objects.create(user=alice, name_id="alice@example.com")
        pending_id = _signed_pending_id()
        # The first answer signs in. Posting the same cookie again (a client
        # that ignores the deletion) finds the id already used.
        first = _idp_post(pending_id)
        self.assertRedirects(first, "/", fetch_redirect_response=False)
        self.assertEqual(first.cookies[views.REQUEST_COOKIE].value, "")
        replayed = _idp_post(pending_id)

        self.assertRedirects(replayed, "/login/?saml=failed", fetch_redirect_response=False)
        # The record is in the database, so every worker process sees it.
        self.assertTrue(SamlUsedRequest.objects.filter(request_id=FakeAuth.request_id).exists())

    def test_used_ids_older_than_a_pending_request_are_pruned(self):
        old = SamlUsedRequest.objects.create(request_id="ONELOGIN_old")
        SamlUsedRequest.objects.filter(pk=old.pk).update(
            used_at=timezone.now() - timedelta(seconds=views._REQUEST_TTL + 60)
        )
        self.assertTrue(views._use_up("ONELOGIN_new"))
        self.assertFalse(SamlUsedRequest.objects.filter(request_id="ONELOGIN_old").exists())
        self.assertFalse(views._use_up("ONELOGIN_new"))

    def test_acs_refuses_a_replayed_same_site_answer(self):
        alice = User.objects.create_user("alice")
        SamlIdentity.objects.create(user=alice, name_id="alice@example.com")
        self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})  # uses up the request id
        self.client.logout()
        replay = self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})
        self.assertRedirects(replay, "/login/?saml=failed", fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_login_also_keeps_the_request_id_in_the_session(self):
        self.client.get(reverse("saml-login"))
        self.assertEqual(self.client.session[views._REQUEST_SESSION_KEY], FakeAuth.request_id)

    def test_acs_checks_the_response_against_the_request_id(self):
        alice = User.objects.create_user("alice")
        SamlIdentity.objects.create(user=alice, name_id="alice@example.com")
        self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})
        self.assertEqual(FakeAuth.seen_request_id, FakeAuth.request_id)

    def test_acs_signs_in_a_known_identity(self):
        alice = User.objects.create_user("alice")
        SamlIdentity.objects.create(user=alice, name_id="alice@example.com")

        response = self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertEqual(int(self.client.session["_auth_user_id"]), alice.pk)
        self.assertEqual(SamlIdentity.objects.count(), 1)

    def test_acs_signs_in_and_honours_a_remembered_next(self):
        alice = User.objects.create_user("alice")
        SamlIdentity.objects.create(user=alice, name_id="alice@example.com")
        session = self.client.session
        session[views._NEXT_SESSION_KEY] = "/tickets/7/"
        session.save()

        response = self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})
        self.assertRedirects(response, "/tickets/7/", fetch_redirect_response=False)

    def test_acs_staff_waits_for_second_factor(self):
        alice = User.objects.create_user("alice", role="agent")
        SamlIdentity.objects.create(user=alice, name_id="alice@example.com")

        response = self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})

        self.assertRedirects(response, reverse("mfa:verify"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(self.client.session[PENDING_KEY]["uid"], str(alice.pk))

    @override_settings(MFA_TRUSTED_IDPS=("saml",))
    def test_acs_trusted_saml_skips_second_factor(self):
        alice = User.objects.create_user("alice", role="agent")
        SamlIdentity.objects.create(user=alice, name_id="alice@example.com")

        response = self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})

        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertEqual(int(self.client.session["_auth_user_id"]), alice.pk)

    def test_acs_provisions_a_new_user_with_the_configured_role(self):
        SamlConfig.objects.filter(pk=1).update(new_user_role="agent")
        FakeAuth.attributes = {"email": ["bob@example.com"], "name": ["Bob Anthony Jones"]}

        response = self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})
        # A freshly provisioned agent must still show Jackil's second factor.
        self.assertRedirects(response, reverse("mfa:verify"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)

        bob = User.objects.get(username="bob")
        self.assertEqual(bob.role, "agent")
        self.assertEqual(bob.email, "bob@example.com")
        self.assertEqual(bob.first_name, "Bob")
        self.assertEqual(bob.last_name, "Anthony Jones")
        self.assertFalse(bob.has_usable_password())
        self.assertEqual(SamlIdentity.objects.get(name_id="alice@example.com").user, bob)

    def test_acs_never_claims_an_existing_local_username(self):
        alice = User.objects.create_user("alice", email="alice@local.example", password="pw")
        FakeAuth.attributes = {"email": ["alice@example.com"]}

        response = self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})
        self.assertRedirects(response, "/", fetch_redirect_response=False)

        saml_user = User.objects.get(username="alice-2")
        self.assertEqual(saml_user.email, "alice@example.com")
        alice.refresh_from_db()
        self.assertEqual(alice.email, "alice@local.example")
        self.assertTrue(alice.has_usable_password())
        self.assertNotEqual(int(self.client.session["_auth_user_id"]), alice.pk)

    def synced(self, email="alice@example.com", source="entra", created=True, **extra):
        user = User.objects.create_user("alice", email, None, **extra)
        ExternalRecord.objects.create(
            organization=user.organization,
            source=source,
            external_id="oid-1",
            model="user",
            object_id=user.pk,
            created=created,
        )
        FakeAuth.attributes = {"email": ["other@example.com"], ENTRA_OBJECT_ID: ["OID-1"]}
        return user

    def sign_in(self):
        self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})
        identity = SamlIdentity.objects.filter(name_id="alice@example.com").first()
        return identity and identity.user

    def test_a_synced_account_is_linked_if_the_settings_say_so(self):
        SamlConfig.objects.filter(pk=1).update(link_synced_accounts=True, allow_new_users=False)
        user = self.synced()
        self.assertEqual(self.sign_in(), user)

    def test_a_synced_account_is_not_linked_by_default(self):
        user = self.synced()
        self.assertNotIn(self.sign_in(), (user, None))

    def test_no_other_account_is_ever_linked(self):
        SamlConfig.objects.filter(pk=1).update(link_synced_accounts=True, allow_new_users=False)
        for change in ({"created": False}, {"source": "csv"}):
            with self.subTest(change), transaction.atomic():
                self.synced(**change)
                self.assertIsNone(self.sign_in())
                transaction.set_rollback(True)

    def test_an_address_opens_no_account(self):
        SamlConfig.objects.filter(pk=1).update(link_synced_accounts=True, allow_new_users=False)
        user = self.synced()
        for others_id in ([], ["oid-2"], [""]):
            FakeAuth.attributes = {"email": [user.email], ENTRA_OBJECT_ID: others_id}
            self.assertIsNone(self.sign_in())

    def test_a_synced_account_with_a_password_or_an_identity_is_not_linked(self):
        SamlConfig.objects.filter(pk=1).update(link_synced_accounts=True, allow_new_users=False)
        user = self.synced()
        SamlIdentity.objects.create(user=user, name_id="somebody-else")
        self.assertIsNone(self.sign_in())
        SamlIdentity.objects.all().delete()
        user.set_password("pw")
        user.save()
        self.assertIsNone(self.sign_in())

    def test_a_switched_off_account_gets_no_second_one(self):
        SamlConfig.objects.filter(pk=1).update(link_synced_accounts=True)
        self.synced(is_active=False)
        self.sign_in()
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(User.objects.count(), 1)

    def test_acs_refuses_new_users_when_not_allowed(self):
        SamlConfig.objects.filter(pk=1).update(allow_new_users=False)

        response = self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})
        self.assertRedirects(response, "/login/?saml=failed", fetch_redirect_response=False)
        self.assertEqual(User.objects.count(), 0)
        self.assertEqual(SamlIdentity.objects.count(), 0)

    def test_acs_errors_and_inactive_users_fail_to_the_login_page(self):
        FakeAuth.errors = ["invalid_response"]
        FakeAuth.reason = "Signature validation failed"
        response = self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})
        self.assertRedirects(response, "/login/?saml=failed", fetch_redirect_response=False)

        FakeAuth.errors = []
        FakeAuth.authenticated = False
        response = self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})
        self.assertRedirects(response, "/login/?saml=failed", fetch_redirect_response=False)

        FakeAuth.authenticated = True
        frozen = User.objects.create_user("frozen", password="pw")
        frozen.is_active = False
        frozen.save()
        SamlIdentity.objects.create(user=frozen, name_id="alice@example.com")
        response = self.client.post(reverse("saml-acs"), {"SAMLResponse": "x"})
        self.assertRedirects(response, "/login/?saml=failed", fetch_redirect_response=False)


class MetadataTests(SamlTestCase):
    def setUp(self):
        super().setUp()
        business_on()
        configure()

    def test_metadata_is_valid_sp_metadata(self):
        response = self.client.get(reverse("saml-metadata"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/samlmetadata+xml")
        body = response.content.decode()
        self.assertIn(f'entityID="{HOST}/saml/metadata/"', body)
        self.assertIn(f'Location="{HOST}/saml/acs/"', body)

    @override_settings(
        SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"), ALLOWED_HOSTS=["help.acme.com"]
    )
    def test_behind_a_tls_proxy_the_addresses_are_https_once_the_header_is_trusted(self):
        # What JACKIL_TRUST_PROXY=1 switches on: the proxy speaks http to
        # Jackil, but the identity provider must be told the https addresses.
        response = self.client.get(
            reverse("saml-metadata"), HTTP_HOST="help.acme.com", HTTP_X_FORWARDED_PROTO="https"
        )
        body = response.content.decode()
        self.assertIn('Location="https://help.acme.com/saml/acs/"', body)
        self.assertIn('entityID="https://help.acme.com/saml/metadata/"', body)

    @override_settings(ALLOWED_HOSTS=["help.acme.com"])
    def test_without_trusting_the_header_a_forged_one_changes_nothing(self):
        response = self.client.get(
            reverse("saml-metadata"), HTTP_HOST="help.acme.com", HTTP_X_FORWARDED_PROTO="https"
        )
        self.assertIn('Location="http://help.acme.com/saml/acs/"', response.content.decode())


class SettingsPageTests(SamlTestCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user("boss", password="pw", role="admin")
        self.agent = User.objects.create_user("helper", password="pw", role="agent")

    def test_settings_page_is_business_only_and_admin_only(self):
        self.client.force_login(self.agent)
        response = self.client.get(reverse("console:saml_settings"))
        self.assertEqual(response.status_code, 402)
        self.assertIn(b"part of SQSY Business", response.content)

        business_on()
        denied = self.client.get(reverse("console:saml_settings"), follow=True)
        self.assertRedirects(denied, reverse("tickets:dashboard"))

        self.client.force_login(self.admin)
        configure()
        page = self.client.get(reverse("console:saml_settings"))
        self.assertEqual(page.status_code, 200)
        body = " ".join(page.content.decode().split())
        self.assertIn(f"{HOST}/saml/acs/", body)
        self.assertIn(f"{HOST}/saml/metadata/", body)
        self.assertIn('class="settings-nav-item tc-coral', body)


class LoginPageTests(SamlTestCase):
    def test_login_page_shows_sso_only_when_active(self):
        page = self.client.get(reverse("accounts:login"))
        self.assertNotContains(page, "Sign in with SSO")

        business_on()
        configure()
        page = self.client.get(reverse("accounts:login"), {"next": "/tickets/"})
        self.assertContains(page, "Sign in with SSO")
        body = page.content.decode()
        self.assertIn(f'href="{reverse("saml-login")}?next=/tickets/"', body)

        SamlConfig.objects.filter(pk=1).update(enabled=False)
        self.assertNotContains(self.client.get(reverse("accounts:login")), "Sign in with SSO")
