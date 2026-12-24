"""Gmail mailboxes (#46): signing in, polling and sending with one token.

FakeGoogle keeps the rules a plain mock would hide: a refresh token comes only
with offline access and fresh consent, and its token answer names the account.
"""

import base64
import io
import json
import smtplib
import socket
import ssl
import threading
import urllib.error
from unittest.mock import patch
from urllib.parse import parse_qs, parse_qsl, urlsplit

from django.core.mail import get_connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.inbox import gmail, oauth
from apps.inbox.email_service import process_due, send_ticket_reply
from apps.inbox.models import Inbox, OutboundEmail
from apps.inbox.poller import connect as open_mailbox
from apps.inbox.poller import poll_inboxes
from apps.tickets.models import Ticket, TicketMessage

from .test_oauth_views import CALLBACK, CODE, id_token

MAILBOX = "help@bakery.example"
ENV = {
    "OAUTH_GOOGLE_CLIENT_ID": "cid",
    "OAUTH_GOOGLE_CLIENT_SECRET": "csecret",
    "OAUTH_REDIRECT_BASE": "https://testserver",
}


class FakeGoogle:
    """Stands in for urllib.request.urlopen."""

    def __init__(self):
        self.asked = []
        self.account = MAILBOX
        self.gives_refresh_token = True
        self.refuses = False

    def __call__(self, request, timeout=None):
        if request.full_url != "https://oauth2.googleapis.com/token":
            raise AssertionError(f"a token went to {request.full_url}")
        fields = dict(parse_qsl(request.data.decode()))
        self.asked.append(fields)
        if self.refuses:
            body = io.BytesIO(b'{"error": "invalid_grant"}')
            raise urllib.error.HTTPError(request.full_url, 400, "error", {}, body)
        answer = {"access_token": f"at-{len(self.asked)}", "expires_in": 3599}
        if fields["grant_type"] == "authorization_code":
            answer["id_token"] = id_token(email=self.account)
            if self.gives_refresh_token:
                answer["refresh_token"] = "rt-google"
        body = io.BytesIO(json.dumps(answer).encode())
        body.status = 200
        return body


class GmailCase(TestCase):
    def setUp(self):
        self.google = FakeGoogle()
        for patcher in (
            patch.dict("os.environ", ENV),
            patch("urllib.request.urlopen", self.google),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def inbox(self, connected=True, **more):
        signed_in = {
            "auth_method": Inbox.AUTH_OAUTH_GOOGLE,
            "oauth_account": MAILBOX,
            "oauth_refresh_token": "rt-old",
        }
        data = {"name": "Support", "email_address": MAILBOX, "is_default": True}
        return Inbox.objects.create(**data, **(signed_in if connected else {}), **more)


class SignInTests(GmailCase):
    def setUp(self):
        super().setUp()
        self.box = self.inbox(connected=False)
        self.client.force_login(User.objects.create_user("root", password="pw", role="admin"))

    def press_connect(self, provider="oauth_google"):
        url = reverse("inbox:oauth_connect", args=[self.box.pk])
        return self.client.post(url, {"provider": provider})

    def come_back(self):
        """Press Connect, sign in at Google, and return."""
        link = self.press_connect().context["sign_in_url"]
        query = {name: values[0] for name, values in parse_qs(urlsplit(link).query).items()}
        page = self.client.get(CALLBACK, {"state": query["state"], "code": CODE}, follow=True)
        self.box.refresh_from_db()
        return link, query, page

    def test_an_admin_connects_a_gmail_mailbox(self):
        link, query, page = self.come_back()
        self.assertTrue(link.startswith("https://accounts.google.com/o/oauth2/v2/auth?"))
        self.assertEqual(
            query["scope"].split(), ["https://mail.google.com/", "openid", "profile", "email"]
        )
        self.assertEqual(
            (query["access_type"], query["code_challenge_method"]), ("offline", "S256")
        )
        self.assertIn("consent", query["prompt"])
        self.assertContains(page, f"is connected to Gmail as {MAILBOX}")
        self.assertTrue(self.box.uses_google)
        self.assertEqual(self.box.oauth_refresh_token, "rt-google")
        self.assertEqual(oauth.access_token(self.box, oauth.IMAP), "at-1")

    def test_somebody_elses_account_is_refused(self):
        self.google.account = "me@gmail.com"
        _, _, page = self.come_back()
        self.assertContains(page, f"that was another account than {MAILBOX}")
        self.assertEqual((self.box.auth_method, self.box.oauth_refresh_token), ("password", ""))

    def test_without_a_refresh_token_it_is_not_connected(self):
        self.google.gives_refresh_token = False
        self.come_back()
        self.assertEqual(self.box.auth_method, "password")

    def test_the_page_offers_only_what_is_set_up(self):
        url = reverse("console:inbox_edit", args=[self.box.pk])
        page = self.client.get(url)
        self.assertContains(page, "Connect Gmail")
        self.assertNotContains(page, "Connect Microsoft 365")
        answer = self.client.post(
            reverse("inbox:oauth_connect", args=[self.box.pk]), {}, follow=True
        )
        self.assertContains(answer, "Set OAUTH_MICROSOFT_CLIENT_ID")

    def test_an_unknown_provider_is_refused(self):
        self.assertEqual(self.press_connect("password").status_code, 400)


class PollTests(GmailCase):
    def test_the_token_goes_only_to_google(self):
        box = self.inbox(imap_host="imap.old.example", imap_port=143, imap_use_ssl=False)
        with patch("apps.inbox.poller.imaplib.IMAP4_SSL") as server:
            open_mailbox(box)
        self.assertEqual(server.call_args.args, ("imap.gmail.com", 993))

    @override_settings(IMAP_VERIFY_CERTIFICATES=False)
    def test_the_certificate_is_checked_whatever_the_setting(self):
        with patch("apps.inbox.poller.imaplib.IMAP4_SSL") as server:
            open_mailbox(self.inbox())
        context = server.call_args.kwargs["ssl_context"]
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_a_password_inbox_checks_it_unless_told_not_to(self):
        box = self.inbox(connected=False, imap_host="imap.own.example")
        for setting, mode in ((True, ssl.CERT_REQUIRED), (False, ssl.CERT_NONE)):
            with (
                self.settings(IMAP_VERIFY_CERTIFICATES=setting),
                patch("apps.inbox.poller.imaplib.IMAP4_SSL") as server,
            ):
                open_mailbox(box)
            self.assertEqual(server.call_args.args, ("imap.own.example", 993))
            self.assertEqual(server.call_args.kwargs["ssl_context"].verify_mode, mode)

    def test_it_is_polled_without_an_imap_server_filled_in(self):
        self.inbox()
        with patch("apps.inbox.poller.imaplib.IMAP4_SSL") as server:
            mailbox = server.return_value
            mailbox.select.return_value = ("OK", [b"0"])
            mailbox.uid.return_value = ("OK", [b""])
            poll_inboxes()
        mechanism, respond = mailbox.authenticate.call_args.args
        self.assertEqual(mechanism, "XOAUTH2")
        self.assertEqual(respond(b""), f"user={MAILBOX}\x01auth=Bearer at-1\x01\x01".encode())
        self.assertIn("ok", Inbox.objects.get().last_poll_status)


class SendTests(GmailCase):
    def reply(self):
        customer = User.objects.create_user("ana", "ana@x.example", "p", role="customer")
        ticket = Ticket.objects.create(title="T", description="D", created_by=customer)
        message = TicketMessage.objects.create(ticket=ticket, body="Done", kind="reply")
        self.assertTrue(send_ticket_reply(message))
        return OutboundEmail.objects.get()

    def test_a_reply_signs_in_with_the_token(self):
        self.inbox(smtp_host="smtp.old.example", smtp_password="old")
        self.reply()
        with patch("apps.inbox.gmail.TokenSMTP") as server:
            server.return_value.sendmail.return_value = {}
            self.assertEqual(process_due()["sent"], 1)
        self.assertEqual(server.call_args.args, ("smtp.gmail.com", 587))
        server.return_value.starttls.assert_called_once()
        server.return_value.login.assert_called_once_with(MAILBOX, "at-1")

    def test_a_withdrawn_sign_in_is_recorded_by_its_code(self):
        self.inbox()
        self.google.refuses = True
        row = self.reply()
        self.assertEqual(process_due()["retried"], 1)
        row.refresh_from_db()
        self.assertEqual(row.last_error, "invalid_grant")


class TokenLoginTests(SimpleTestCase):
    """The sign-in itself, against a server that answers as smtp.gmail.com does."""

    def sign_in(self, accepts):
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        heard = []

        def server():
            with theirs.makefile("rwb") as line:

                def say(text):
                    line.write(text + b"\r\n")
                    line.flush()

                line.readline()  # EHLO
                say(b"250-smtp.example\r\n250 AUTH LOGIN XOAUTH2")
                heard.append(line.readline())
                if accepts:
                    return say(b"235 2.7.0 Accepted")
                say(b"334 " + base64.b64encode(b'{"status":"400"}'))
                heard.append(line.readline())
                return say(b"535 5.7.8 Username and Password not accepted")

        thread = threading.Thread(target=server, daemon=True)
        thread.start()
        smtp = gmail.TokenSMTP()
        smtp.sock, smtp.file = ours, None
        try:
            smtp.login("a@x.example", "the-token")
        finally:
            thread.join(5)
        return heard

    def test_the_token_is_accepted(self):
        words = self.sign_in(accepts=True)[0].split()
        self.assertEqual(words[:2], [b"AUTH", b"XOAUTH2"])
        self.assertEqual(
            base64.b64decode(words[2]), b"user=a@x.example\x01auth=Bearer the-token\x01\x01"
        )

    def test_a_refusal_is_an_error_without_the_token(self):
        with self.assertRaises(smtplib.SMTPAuthenticationError) as refused:
            self.sign_in(accepts=False)
        self.assertNotIn("the-token", str(refused.exception))

    def test_settings_for_another_server_are_not_used(self):
        backend = get_connection(
            "apps.inbox.gmail.GmailBackend", host="evil.example", port=25, use_tls=False
        )
        self.assertEqual(
            (backend.host, backend.port, backend.use_tls), ("smtp.gmail.com", 587, True)
        )
