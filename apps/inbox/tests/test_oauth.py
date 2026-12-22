"""Microsoft 365 mailboxes (#46): tokens, XOAUTH2 polling, sending with Graph.

FakeMicrosoft keeps the documented rules that a plain mock would hide: a token
is for one service only (the one the first scope names), and Graph answers 401
to any other token.
"""

import base64
import io
import json
import urllib.error
import urllib.parse
from datetime import timedelta
from email import message_from_bytes
from unittest.mock import patch

from django.core import mail
from django.core.management import call_command
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.inbox import oauth
from apps.inbox.email_service import process_due, send_ticket_reply
from apps.inbox.models import Inbox, OutboundEmail
from apps.tickets.models import Ticket, TicketMessage
from config import crypto

REFRESH = "rt-abcdef0123456789"
MAILBOX = "support@contoso.example"
ENV = {
    "OAUTH_MICROSOFT_CLIENT_ID": "cid",
    "OAUTH_MICROSOFT_CLIENT_SECRET": "csecret",
    "OAUTH_MICROSOFT_TENANT": "contoso.example",
}


class FakeMicrosoft:
    """Stands in for urllib.request.urlopen."""

    def __init__(self):
        self.token_requests = []
        self.sent = []  # (url, parsed email)
        self.token_error = None
        self.send_error = None
        self.new_refresh_token = None

    def __call__(self, request, timeout=None):
        if request.full_url.startswith("https://login.microsoftonline.com/"):
            return self._token(request)
        return self._send(request)

    def _reply(self, request, status, payload):
        body = io.BytesIO(json.dumps(payload).encode())
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "error", {}, body)
        body.status = status
        return body

    def _token(self, request):
        fields = dict(urllib.parse.parse_qsl(request.data.decode()))
        self.token_requests.append(fields)
        if self.token_error:
            return self._reply(request, 400, self.token_error)
        host = urllib.parse.urlsplit(fields["scope"].split()[0]).hostname
        payload = {"access_token": f"at-{host}", "expires_in": 3600}
        if self.new_refresh_token:
            payload["refresh_token"] = self.new_refresh_token
        return self._reply(request, 200, payload)

    def _send(self, request):
        if request.get_header("Authorization") != "Bearer at-graph.microsoft.com":
            return self._reply(request, 401, {"error": {"code": "InvalidAuthenticationToken"}})
        if self.send_error:
            return self._reply(request, *self.send_error)
        if request.get_header("Content-type") != "text/plain":
            return self._reply(request, 400, {"error": {"code": "BadRequest"}})
        self.sent.append(
            (request.full_url, message_from_bytes(base64.b64decode(request.data, validate=True)))
        )
        return self._reply(request, 202, {})


class MicrosoftCase(TestCase):
    def setUp(self):
        self.microsoft = FakeMicrosoft()
        for patcher in (
            patch.dict("os.environ", ENV),
            patch("urllib.request.urlopen", self.microsoft),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _inbox(self, **kwargs):
        defaults = {
            "name": "Support",
            "email_address": MAILBOX,
            "is_default": True,
            "auth_method": Inbox.AUTH_OAUTH_MICROSOFT,
            "oauth_account": MAILBOX,
            "oauth_refresh_token": REFRESH,
        }
        return Inbox.objects.create(**{**defaults, **kwargs})


class TokenTests(MicrosoftCase):
    def test_refresh_not_called_when_fresh(self):
        inbox = self._inbox(
            oauth_imap_token="cached", oauth_imap_expires_at=timezone.now() + timedelta(minutes=5)
        )
        self.assertEqual(oauth.access_token(inbox, oauth.IMAP), "cached")
        self.assertEqual(self.microsoft.token_requests, [])

    def test_refresh_called_when_token_expired(self):
        inbox = self._inbox(oauth_imap_token="old", oauth_imap_expires_at=timezone.now())
        self.microsoft.new_refresh_token = "rt-2"
        self.assertEqual(oauth.access_token(inbox, oauth.IMAP), "at-outlook.office.com")
        self.assertEqual(self.microsoft.token_requests[0]["refresh_token"], REFRESH)
        inbox.refresh_from_db()
        self.assertEqual(inbox.oauth_refresh_token, "rt-2")
        self.assertGreater(inbox.oauth_imap_expires_at, timezone.now())

    def test_each_service_gets_its_own_token(self):
        inbox = self._inbox()
        self.assertEqual(oauth.access_token(inbox, oauth.IMAP), "at-outlook.office.com")
        self.assertEqual(oauth.access_token(inbox, oauth.GRAPH), "at-graph.microsoft.com")
        for fields in self.microsoft.token_requests:
            hosts = {urllib.parse.urlsplit(s).hostname for s in fields["scope"].split()}
            self.assertEqual(len(hosts - {None}), 1, "one service per token request")

    def test_an_old_copy_uses_the_token_another_worker_fetched(self):
        inbox = self._inbox()
        old_copy = Inbox.objects.get(pk=inbox.pk)
        oauth.access_token(inbox, oauth.GRAPH)
        self.assertEqual(oauth.access_token(old_copy, oauth.GRAPH), "at-graph.microsoft.com")
        self.assertEqual(len(self.microsoft.token_requests), 1)

    def test_an_inbox_disconnected_meanwhile_gets_no_token_stored(self):
        inbox = self._inbox()
        Inbox.objects.filter(pk=inbox.pk).update(
            auth_method=Inbox.AUTH_PASSWORD, oauth_refresh_token=""
        )
        oauth.refresh_access_token(inbox, oauth.IMAP)
        stored = Inbox.objects.get(pk=inbox.pk)
        self.assertEqual((stored.oauth_imap_token, stored.oauth_refresh_token), ("", ""))

    def test_failures_name_the_error_code_and_no_token(self):
        inbox = self._inbox()
        self.microsoft.token_error = {
            "error": "invalid_grant",
            "error_description": f"refresh token {REFRESH} was revoked",
        }
        with self.assertRaises(oauth.OAuthError) as caught:
            oauth.access_token(inbox, oauth.IMAP)
        self.assertEqual(str(caught.exception), "invalid_grant")
        with (
            patch("urllib.request.urlopen", side_effect=OSError(f"while posting {REFRESH}")),
            self.assertRaises(oauth.OAuthError) as caught,
        ):
            oauth.access_token(inbox, oauth.IMAP)
        self.assertEqual(str(caught.exception), "provider_unreachable")

    def test_without_an_app_or_a_sign_in_nothing_is_sent(self):
        with self.assertRaisesRegex(oauth.OAuthError, "not_connected"):
            oauth.access_token(self._inbox(oauth_refresh_token=""), oauth.IMAP)
        inbox = Inbox.objects.get()
        inbox.oauth_refresh_token = REFRESH
        inbox.save()
        with (
            patch.dict("os.environ", {"OAUTH_MICROSOFT_CLIENT_ID": ""}),
            self.assertRaisesRegex(oauth.OAuthError, "not_configured"),
        ):
            oauth.access_token(inbox, oauth.IMAP)
        self.assertEqual(self.microsoft.token_requests, [])

    def test_long_tokens_are_stored_encrypted(self):
        # An account in many groups gets tokens of several thousand characters.
        long_token = "t" * 6000
        inbox = self._inbox(oauth_refresh_token=long_token, oauth_graph_token=long_token)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT oauth_refresh_token, oauth_graph_token FROM inbox_inbox WHERE id = %s",
                [inbox.pk],
            )
            raw = cursor.fetchone()
        for value in raw:
            self.assertTrue(value.startswith(crypto.PREFIX))
            self.assertNotIn(long_token, value)
        self.assertEqual(Inbox.objects.get(pk=inbox.pk).oauth_graph_token, long_token)


class PollTests(MicrosoftCase):
    def _poll(self):
        """Run poll_inbox; returns the mocked IMAP class and connection."""
        with patch("imaplib.IMAP4_SSL") as cls:
            conn = cls.return_value
            conn.select.return_value = ("OK", [b"0"])
            conn.uid.return_value = ("OK", [b""])
            call_command("poll_inbox", stdout=io.StringIO())
        return cls, conn

    def test_poll_uses_xoauth2_for_oauth_inbox(self):
        # Settings left from its password days must not receive the token.
        inbox = self._inbox(imap_host="imap.old-provider.example", imap_use_ssl=False)
        cls, conn = self._poll()
        self.assertEqual(cls.call_args.args, ("outlook.office365.com", 993))
        conn.login.assert_not_called()
        mechanism, respond = conn.authenticate.call_args[0]
        self.assertEqual(mechanism, "XOAUTH2")
        self.assertEqual(
            respond(b""), f"user={MAILBOX}\x01auth=Bearer at-outlook.office.com\x01\x01".encode()
        )
        self.assertIsNone(respond(b'{"status":"401"}'), "a refused token is not sent again")
        inbox.refresh_from_db()
        self.assertEqual(inbox.last_poll_status, "ok: 0 message(s)")

    def test_an_inbox_without_an_imap_host_is_polled_only_with_microsoft(self):
        self._inbox()
        Inbox.objects.create(name="Send only", email_address="out@contoso.example")
        cls, _ = self._poll()
        self.assertEqual(cls.call_count, 1)

    def test_a_refused_refresh_is_the_poll_status_and_opens_no_connection(self):
        inbox = self._inbox()
        self.microsoft.token_error = {"error": "invalid_grant", "error_description": REFRESH}
        cls, _ = self._poll()
        cls.assert_not_called()
        inbox.refresh_from_db()
        self.assertEqual(inbox.last_poll_status, "error: invalid_grant")

    def test_password_inbox_still_uses_login(self):
        self._inbox(
            auth_method=Inbox.AUTH_PASSWORD,
            imap_host="imap.example.com",
            imap_username="agent",
            imap_password="hunter2",
        )
        cls, conn = self._poll()
        self.assertEqual(cls.call_args.args, ("imap.example.com", 993))
        conn.login.assert_called_once_with("agent", "hunter2")
        conn.authenticate.assert_not_called()


class SendTests(MicrosoftCase):
    def _reply(self):
        agent = User.objects.create_user("agent", "agent@x.com", "p", role="agent")
        ticket = Ticket.objects.create(
            title="Drucker läuft nicht", created_by=agent, requester_email="cust@example.com"
        )
        TicketMessage.objects.create(
            ticket=ticket, kind="incoming_email", body="help", message_id="<in-1@example.com>"
        )
        message = TicketMessage.objects.create(
            ticket=ticket, author=agent, kind="reply", body="Schöne Grüße", is_public=True
        )
        self.assertTrue(send_ticket_reply(message))
        return ticket, message

    def test_graph_send_for_oauth_inbox(self):
        self._inbox(smtp_host="smtp.old-provider.example")
        ticket, message = self._reply()
        self.assertEqual(process_due()["sent"], 1)
        ((url, email),) = self.microsoft.sent
        self.assertEqual(url, "https://graph.microsoft.com/v1.0/me/sendMail")
        self.assertEqual(email["To"], "cust@example.com")
        self.assertEqual(email["In-Reply-To"], "<in-1@example.com>")
        self.assertIn(ticket.reply_token, email["Reply-To"])
        text = email.get_payload(0)
        self.assertEqual(text.get_payload(decode=True).decode().strip(), "Schöne Grüße")
        self.assertEqual(mail.outbox, [])
        message.refresh_from_db()
        self.assertEqual(message.email_status, "sent")

    def test_a_shared_mailbox_sends_as_itself(self):
        self._inbox(oauth_account="alice@contoso.example")
        self._reply()
        process_due()
        self.assertEqual(
            self.microsoft.sent[0][0], f"https://graph.microsoft.com/v1.0/users/{MAILBOX}/sendMail"
        )

    def test_failures_are_retried_and_recorded_without_a_token(self):
        self._inbox()
        self._reply()
        self.microsoft.send_error = (403, {"error": {"code": "ErrorAccessDenied", "message": "x"}})
        self.assertEqual(process_due()["retried"], 1)
        self.assertEqual(OutboundEmail.objects.get().last_error, "ErrorAccessDenied")
        Inbox.objects.update(oauth_graph_token="", oauth_graph_expires_at=None)
        self.microsoft.token_error = {"error": "invalid_grant", "error_description": REFRESH}
        self.assertEqual(process_due(now=timezone.now() + timedelta(days=1))["retried"], 1)
        self.assertEqual(OutboundEmail.objects.get().last_error, "invalid_grant")

    def test_password_inbox_still_sends_smtp(self):
        self._inbox(auth_method=Inbox.AUTH_PASSWORD)
        self._reply()
        process_due()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(self.microsoft.sent, [])
