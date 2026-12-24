"""Connecting a mailbox to Microsoft 365 from the console (#46)."""

import base64
import hashlib
import json
from unittest.mock import patch
from urllib.parse import parse_qs, parse_qsl, urlsplit

from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.inbox import oauth
from apps.inbox.models import Inbox
from apps.tenancy.models import Organization

from .test_oauth import MAILBOX, FakeMicrosoft, MicrosoftCase

CALLBACK = "/inbox/oauth/callback/"
CODE = "code-1"


def id_token(**claims):
    body = base64.urlsafe_b64encode(json.dumps({"aud": "cid", **claims}).encode())
    return f"header.{body.rstrip(b'=').decode()}.signature"


class SignInMicrosoft(FakeMicrosoft):
    """Adds the code exchange. A code works once, with the verifier of the
    challenge it was issued for and the redirect address of that request."""

    challenge = redirect_uri = None
    claims = {"email": MAILBOX}

    def _token(self, request):
        fields = dict(parse_qsl(request.data.decode()))
        if fields["grant_type"] != "authorization_code":
            return super()._token(request)
        digest = hashlib.sha256(fields.get("code_verifier", "").encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        expected = (CODE, self.challenge, self.redirect_uri)
        if (fields["code"], challenge, fields["redirect_uri"]) != expected:
            return self._reply(request, 400, {"error": "invalid_grant"})
        self.challenge = None
        self.token_requests.append(fields)
        hosts = {urlsplit(s).hostname for s in fields["scope"].split()} - {None}
        if len(hosts) != 1:
            return self._reply(request, 400, {"error": "invalid_scope"})
        payload = {
            "access_token": f"at-{hosts.pop()}",
            "refresh_token": "rt-new",
            "expires_in": 3600,
            "id_token": id_token(**self.claims),
        }
        return self._reply(request, 200, {k: v for k, v in payload.items() if k != self.leave_out})

    leave_out = None


class ConnectCase(MicrosoftCase):
    def setUp(self):
        super().setUp()
        self.microsoft = SignInMicrosoft()
        for patcher in (
            patch("urllib.request.urlopen", self.microsoft),
            patch.dict("os.environ", {"OAUTH_REDIRECT_BASE": "https://testserver/"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.inbox = self._inbox(
            auth_method=Inbox.AUTH_PASSWORD, oauth_account="", oauth_refresh_token=""
        )
        self.admin = User.objects.create_user("root", password="pw", role="admin")
        self.client.force_login(self.admin)

    def connect(self, inbox=None, prefix=""):
        """Press Connect; returns the query of the link to Microsoft."""
        page = self.client.post(f"{prefix}/inbox/oauth/{(inbox or self.inbox).pk}/connect/")
        self.assertEqual(page.status_code, 200)
        link = page.context["sign_in_url"]
        query = {name: values[0] for name, values in parse_qs(urlsplit(link).query).items()}
        self.microsoft.challenge = query["code_challenge"]
        self.microsoft.redirect_uri = query["redirect_uri"]
        return link, query

    def back(self, state, **query):
        return self.client.get(CALLBACK, {"state": state, "code": CODE, **query})

    def assert_not_connected(self):
        self.inbox.refresh_from_db()
        self.assertEqual(self.inbox.auth_method, Inbox.AUTH_PASSWORD)
        self.assertEqual((self.inbox.oauth_refresh_token, self.inbox.oauth_imap_token), ("", ""))


class ConnectTests(ConnectCase):
    def test_connect_links_to_microsoft(self):
        link, query = self.connect()
        self.assertTrue(
            link.startswith("https://login.microsoftonline.com/contoso.example/oauth2/v2.0/auth")
        )
        self.assertEqual(query["scope"].split(), oauth.MICROSOFT.consent_scopes())
        self.assertEqual(query["redirect_uri"], "https://testserver" + CALLBACK)
        self.assertEqual(query["code_challenge_method"], "S256")
        self.assertNotIn(self.client.session["oauth_connect"]["verifier"], link)
        self.assertNotEqual(self.connect()[1]["state"], query["state"])

    def test_the_page_is_not_cached(self):
        page = self.client.post(reverse("inbox:oauth_connect", args=[self.inbox.pk]))
        self.assertIn("no-store", page["Cache-Control"])

    def test_callback_stores_tokens(self):
        self._stale_graph_token()
        _, query = self.connect()
        page = self.back(query["state"])
        self.assertRedirects(page, reverse("console:inbox_edit", args=[self.inbox.pk]))
        self.inbox.refresh_from_db()
        self.assertTrue(self.inbox.uses_microsoft)
        self.assertEqual(self.inbox.oauth_account, MAILBOX)
        self.assertEqual(self.inbox.oauth_refresh_token, "rt-new")
        self.assertEqual(oauth.access_token(self.inbox, oauth.IMAP), "at-outlook.office.com")
        self.assertGreater(self.inbox.oauth_imap_expires_at, timezone.now())
        # The one of the account connected before must not be used.
        self.assertEqual(self.inbox.oauth_graph_token, "")
        self.assertEqual(oauth.access_token(self.inbox, oauth.GRAPH), "at-graph.microsoft.com")

    def _stale_graph_token(self):
        self.inbox.oauth_graph_token = "at-of-someone-else"
        self.inbox.oauth_graph_expires_at = timezone.now() + timezone.timedelta(hours=1)
        self.inbox.save()

    def test_callback_rejects_bad_state(self):
        self.connect()
        for state in ("wrong", "", "é"):
            with self.subTest(state=state):
                self.assertEqual(self.back(state).status_code, 400)
        self.assert_not_connected()
        self.assertEqual(self.microsoft.token_requests, [])

    def test_callback_without_a_sign_in_is_refused(self):
        self.assertEqual(self.back("").status_code, 400)

    def test_state_works_once(self):
        _, query = self.connect()
        self.back(query["state"])
        self.assertEqual(self.back(query["state"]).status_code, 400)

    def test_a_wrong_state_ends_the_sign_in(self):
        _, query = self.connect()
        self.back("wrong")
        self.assertEqual(self.back(query["state"]).status_code, 400)

    def test_an_old_sign_in_is_refused(self):
        _, query = self.connect()
        with patch(
            "apps.inbox.oauth_views.time.time", return_value=timezone.now().timestamp() + 901
        ):
            self.assertEqual(self.back(query["state"]).status_code, 400)
        self.assert_not_connected()

    def test_a_shared_mailbox_keeps_the_account_that_signed_in(self):
        self.microsoft.claims = {"preferred_username": "jane@contoso.example"}
        _, query = self.connect()
        self.back(query["state"])
        self.inbox.refresh_from_db()
        self.assertEqual(self.inbox.oauth_account, "jane@contoso.example")

    def test_the_address_wins_over_a_different_sign_in_name(self):
        self.microsoft.claims = {
            "email": "s.upport@contoso.example",
            "preferred_username": MAILBOX.upper(),
        }
        _, query = self.connect()
        self.back(query["state"])
        self.inbox.refresh_from_db()
        self.assertEqual(self.inbox.oauth_account, MAILBOX.upper())

    def test_an_answer_that_is_not_for_us_or_incomplete_stores_nothing(self):
        for claims, leave_out in (
            ({"aud": "another-app", "email": MAILBOX}, None),
            ({}, None),
            ({"email": MAILBOX}, "id_token"),
            ({"email": MAILBOX}, "refresh_token"),
            ({"email": MAILBOX}, "access_token"),
        ):
            with self.subTest(claims=claims, leave_out=leave_out):
                self.microsoft.claims, self.microsoft.leave_out = claims, leave_out
                _, query = self.connect()
                self.assertEqual(self.back(query["state"]).status_code, 302)
                self.assert_not_connected()

    def test_declined_consent_is_reported_without_echoing_the_address_bar(self):
        for error, shown in (("access_denied", "access_denied"), ("<b>call us</b>", "unknown_err")):
            _, query = self.connect()
            page = self.client.get(CALLBACK, {"state": query["state"], "error": error}, follow=True)
            self.assertContains(page, shown)
            self.assertNotContains(page, "call us")
        self.assert_not_connected()

    def test_disconnect_clears_tokens(self):
        inbox = self._inbox(
            email_address="b@contoso.example",
            oauth_imap_token="a",
            oauth_graph_token="b",
            oauth_imap_expires_at=timezone.now(),
            oauth_graph_expires_at=timezone.now(),
        )
        self.client.post(reverse("inbox:oauth_disconnect", args=[inbox.pk]))
        inbox.refresh_from_db()
        self.assertEqual(inbox.auth_method, Inbox.AUTH_PASSWORD)
        for service in ("imap", "graph"):
            self.assertEqual(getattr(inbox, f"oauth_{service}_token"), "")
            self.assertIsNone(getattr(inbox, f"oauth_{service}_expires_at"))
        self.assertEqual((inbox.oauth_refresh_token, inbox.oauth_account), ("", ""))

    def test_non_admin_cannot_connect(self):
        self.client.force_login(User.objects.create_user("agent", password="pw", role="agent"))
        for name in ("oauth_connect", "oauth_disconnect"):
            page = self.client.post(reverse(f"inbox:{name}", args=[self.inbox.pk]))
            self.assertRedirects(page, "/", fetch_redirect_response=False)
        self.assertNotIn("oauth_connect", self.client.session)

    def test_a_demoted_admin_cannot_finish(self):
        _, query = self.connect()
        User.objects.filter(pk=self.admin.pk).update(role="agent")
        self.back(query["state"])
        self.assert_not_connected()

    def test_connect_needs_a_post(self):
        page = self.client.get(reverse("inbox:oauth_connect", args=[self.inbox.pk]))
        self.assertEqual(page.status_code, 405)

    def test_connect_refused_when_it_could_not_finish(self):
        for env, words in (
            ({"OAUTH_REDIRECT_BASE": ""}, "Set OAUTH_REDIRECT_BASE"),
            ({"OAUTH_REDIRECT_BASE": "https://help.example"}, "Open Jackil at https://help.exam"),
            ({"OAUTH_MICROSOFT_CLIENT_SECRET": ""}, "OAUTH_MICROSOFT_CLIENT_SECRET first"),
        ):
            with self.subTest(env=env), patch.dict("os.environ", env):
                url = reverse("inbox:oauth_connect", args=[self.inbox.pk])
                self.assertContains(self.client.post(url, follow=True), words)
                self.assertNotIn("oauth_connect", self.client.session)

    def test_buttons(self):
        url = reverse("console:inbox_edit", args=[self.inbox.pk])
        self.assertContains(self.client.get(url), "Connect Microsoft 365")
        with patch.dict("os.environ", {"OAUTH_MICROSOFT_CLIENT_ID": ""}):
            self.assertNotContains(self.client.get(url), "Connect Microsoft 365")
        _, query = self.connect()
        self.back(query["state"])
        self.assertContains(self.client.get(url), "Disconnect")
        self.assertContains(self.client.get(reverse("console:inbox_list")), "Microsoft 365 ✓")


class OrganizationTests(ConnectCase):
    """The same round trip for an inbox of an organization at /o/<slug>/."""

    def setUp(self):
        super().setUp()
        self.beta = Organization.objects.create(name="Beta", slug="beta")
        self.theirs = self._inbox(
            organization=self.beta,
            email_address="help@beta.example",
            auth_method=Inbox.AUTH_PASSWORD,
        )

    def test_the_sign_in_comes_back_to_the_organization_it_started_in(self):
        self.beta.memberships.create(user=self.admin)
        _, query = self.connect(self.theirs, prefix="/o/beta")
        self.assertEqual(query["redirect_uri"], "https://testserver" + CALLBACK)
        # Meanwhile the admin opens the other organization in a second tab.
        session = self.client.session
        session["org_id"] = self.inbox.organization_id
        session.save()
        page = self.back(query["state"])
        self.assertIn(f"/o/beta/settings/email/{self.theirs.pk}/", page["Location"])
        self.theirs.refresh_from_db()
        self.assertTrue(self.theirs.uses_microsoft)

    def test_someone_who_left_meanwhile_connects_nothing(self):
        self.beta.memberships.create(user=self.admin)
        _, query = self.connect(self.theirs, prefix="/o/beta")
        self.beta.memberships.filter(user=self.admin).delete()
        self.assertEqual(self.back(query["state"]).status_code, 404)
        self.assertEqual(self.microsoft.token_requests, [])
