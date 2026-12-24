"""Tickets from Zammad and Freshdesk, over HTTP from a server that answers as
their documentation says."""

import http.server
import json
import tempfile
import threading
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.core import mail
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from apps.accounts.models import Department, User
from apps.api.models import Webhook, WebhookDelivery
from apps.imports.helpdesks import Gone, HelpdeskError
from apps.imports.helpdesks.save import _plain_name
from apps.imports.helpdesks.site import Site
from apps.imports.models import ExternalRecord
from apps.inbox.models import Inbox, OutboundEmail
from apps.notifications.models import Notification
from apps.tenancy.models import Organization
from apps.tickets.models import Attachment, Ticket, TicketMessage

DAY = "2026-03-0{}T10:00:00.000Z"


class Helpdesk(http.server.BaseHTTPRequestHandler):
    """Answers with ``pages[path]``: a list is given out by pages of two."""

    def do_GET(self):
        parts = urlsplit(self.path)
        query = {name: values[0] for name, values in parse_qs(parts.query).items()}
        self.server.asked.append((parts.path, query, self.headers.get("Authorization")))
        busy = self.server.busy
        if busy:
            return self._send(busy.pop(0), b"", {"Retry-After": "7"})
        found = self.server.pages.get(parts.path)
        if found is None:
            return self._send(404, b"{}")
        if isinstance(found, int):
            return self._send(found, b"", {"Location": "https://elsewhere.example/"})
        if isinstance(found, list) and "page" in query:
            start = (int(query["page"]) - 1) * 2
            found = found[start : start + 2]
        self._send(200, found if isinstance(found, bytes) else json.dumps(found).encode())

    def _send(self, status, body, headers=None):
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class HelpdeskCase(TestCase):
    command = key = ""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.media = Path(folder.name)
        self.enterContext(override_settings(MEDIA_ROOT=folder.name, MAX_ATTACHMENT_SIZE=50))
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Helpdesk)
        self.server.pages, self.server.asked, self.server.busy = {}, [], []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.sleep = self.enterContext(patch("apps.imports.helpdesks.site.time.sleep"))
        self.enterContext(patch.dict("os.environ", {self.key: "s3cret"} if self.key else {}))
        self.home = Organization.default()
        self.ann = self.staff("ann")

    def staff(self, name, organization=None):
        return User.objects.create_user(
            name, f"{name}@us.example", "x", role="agent", organization=organization or self.home
        )

    def run_import(self, **options):
        out = StringIO()
        call_command(self.command, url=self.url, allow_http=True, stdout=out, **options)
        return out.getvalue()

    def files(self):
        return [path for path in self.media.rglob("*") if path.is_file()]


class ZammadTests(HelpdeskCase):
    command, key = "import_zammad", "ZAMMAD_TOKEN"

    def setUp(self):
        super().setUp()
        self.tickets = self.server.pages["/api/v1/tickets"] = []
        for pk, first, email in ((2, "Ann", "ann@us.example"), (3, "Cy", "Cy@Client.example")):
            self.server.pages[f"/api/v1/users/{pk}"] = {
                "firstname": first,
                "lastname": "Lee",
                "email": email,
                "phone": "555 0100",
            }
        self.server.pages["/api/v1/users/4"] = {"firstname": "Gus", "email": "gus@old.example"}

    def ticket(self, *articles, pk=10, **data):
        self.tickets.append(
            {
                "id": pk,
                "number": f"220{pk}",
                "title": "Printer\r\non fire",
                "state": "open",
                "priority": "2 normal",
                "customer_id": 3,
                "owner_id": 2,
                "group": "Sales",
                "create_article_type": "email",
                "created_at": DAY.format(1),
                "updated_at": DAY.format(5),
                "close_at": None,
            }
            | data
        )
        first = self.article(id=1, sender="Customer", created_by_id=3, body="It burns")
        self.server.pages[f"/api/v1/ticket_articles/by_ticket/{pk}"] = [
            row | {"ticket_id": pk} for row in (articles or [first])
        ]

    def article(self, **data):
        return {
            "id": 1,
            "ticket_id": 10,
            "body": "Hi",
            "content_type": "text/plain",
            "type": "email",
            "sender": "Agent",
            "internal": False,
            "from": "Somebody <any@thing.example>",
            "created_by_id": 2,
            "created_at": DAY.format(2),
            "attachments": [],
        } | data

    def file(self, pk, name, content=b"data", ticket=10, article=1, **data):
        path = f"/api/v1/ticket_attachment/{ticket}/{article}/{pk}"
        self.server.pages[path] = content
        about = {"Mime-Type": "text/plain"}
        size = str(len(content))
        return {"id": pk, "filename": name, "size": size, "preferences": about} | data

    def test_a_ticket_with_its_people_and_dates(self):
        sales = Department.objects.create(name="Sales", organization=self.home)
        self.ticket()
        self.assertEqual(self.run_import(), "created=1 updated=0 skipped=0 errors=0\n")
        ticket = Ticket.objects.get()
        self.assertEqual((ticket.title, ticket.description), ("Printer on fire", "It burns"))
        self.assertEqual((ticket.status, ticket.priority), ("open", "medium"))
        self.assertEqual((ticket.source, ticket.department), ("email", sales))
        self.assertEqual((ticket.assigned_to, ticket.organization), (self.ann, self.home))
        self.assertEqual(list(ticket.assigned_users.all()), [self.ann])
        cy = ticket.created_by
        self.assertEqual(
            (cy.email, cy.role, cy.phone), ("cy@client.example", "customer", "555 0100")
        )
        self.assertEqual((cy.get_full_name(), cy.has_usable_password()), ("Cy Lee", False))
        self.assertEqual(ticket.requester_email, "cy@client.example")
        self.assertEqual(ticket.created_at, datetime(2026, 3, 1, 10, tzinfo=UTC))
        self.assertEqual(ticket.updated_at, datetime(2026, 3, 5, 10, tzinfo=UTC))
        self.assertIsNone(ticket.closed_at)
        note = ticket.messages.get()
        self.assertEqual((note.kind, note.is_public), ("system", False))
        self.assertEqual(note.body, "Imported from Zammad, where it was #22010")
        self.assertEqual({asked[2] for asked in self.server.asked}, {"Token token=s3cret"})

    def test_states_and_priorities(self):
        expected = {
            ("new", "1 low"): ("open", "low"),
            ("pending reminder", "3 high"): ("pending", "high"),
            ("pending close", "2 normal"): ("pending", "medium"),
            ("closed", "vip"): ("closed", "medium"),
            ("merged", "2 normal"): ("closed", "medium"),
            ("waiting for parts", "2 normal"): ("open", "medium"),
        }
        for pk, (state, priority) in enumerate(expected, start=20):
            self.ticket(pk=pk, state=state, priority=priority, close_at=DAY.format(4))
        self.assertIn("created=6", self.run_import())
        rows = Ticket.objects.order_by("pk").values_list("status", "priority")
        self.assertEqual(list(rows), list(expected.values()))
        closed = Ticket.objects.filter(status="closed").first()
        self.assertEqual(closed.closed_at, datetime(2026, 3, 4, 10, tzinfo=UTC))
        last = TicketMessage.objects.filter(kind="system").latest("pk")
        self.assertIn("Its state there was “waiting for parts”", last.body)

    def test_messages_in_order_and_who_said_them(self):
        self.ticket(
            self.article(id=1, sender="Customer", created_by_id=3, body="It burns"),
            self.article(id=2, body="<p>Which<br>one?</p>", content_type="text/html"),
            self.article(id=3, internal=True, type="note", body="Again..."),
            self.article(id=4, created_by_id=4, body="Gus here", created_at=DAY.format(3)),
            self.article(
                id=5,
                sender="Customer",
                created_by_id=3,
                message_id="<m5@client.example>",
                created_at=DAY.format(3),
            ),
            self.article(id=6, created_by_id=4, internal=True, created_at=DAY.format(4)),
        )
        self.run_import()
        ticket = Ticket.objects.get()
        said = ticket.messages.exclude(kind="system").order_by("pk")
        self.assertEqual(
            [(row.kind, row.author, row.is_public, row.body) for row in said],
            [
                ("reply", self.ann, True, "Which\none?"),
                ("note", self.ann, False, "Again..."),
                ("outgoing_email", None, True, "Gus here"),
                ("incoming_email", ticket.created_by, True, "Hi"),
                ("note", None, False, "Gus <gus@old.example>:\n\nHi"),
            ],
        )
        self.assertEqual(said[2].author_display, "Gus <gus@old.example>")
        self.assertEqual([row.message_id for row in said], ["", "", "", "<m5@client.example>", ""])
        self.assertEqual(ticket.first_responded_at, datetime(2026, 3, 2, 10, tzinfo=UTC))
        self.assertFalse(User.objects.filter(email="gus@old.example").exists())

    def test_a_customer_is_never_taken_for_staff(self):
        # From can say anything, and so can the address of a customer there.
        self.ticket(
            self.article(id=1, sender="Customer", created_by_id=3),
            self.article(id=2, sender="Customer", created_by_id=2, **{"from": "ann@us.example"}),
        )
        self.run_import()
        said = TicketMessage.objects.exclude(kind="system").get()
        self.assertEqual((said.author, said.kind), (None, "incoming_email"))

    def test_a_private_first_note_is_not_the_description(self):
        self.ticket(self.article(internal=True, body="Owes us money"))
        self.run_import()
        ticket = Ticket.objects.get()
        self.assertEqual(ticket.description, "")
        self.assertFalse(ticket.messages.get(kind="note").is_public)

    def test_files(self):
        self.ticket(
            self.article(
                id=1,
                sender="Customer",
                created_by_id=3,
                attachments=[
                    self.file(1, "../../secret.txt", b"one"),
                    self.file(2, "big.bin", b"x" * 51),
                    self.file(3, "liar.bin", b"x" * 51, size="3"),
                    self.file(4, "gone.txt", ticket=99),
                ],
            ),
            self.article(
                id=2, internal=True, inline_attachments=[self.file(5, "shot.png", article=2)]
            ),
        )
        out = self.run_import()
        self.assertIn("created=1", out)
        for problem in ("big.bin is too large", "liar.bin was left out", "gone.txt was left out"):
            self.assertIn(problem, out)
            self.assertIn(problem, TicketMessage.objects.get(kind="system").body)
        one, shot = Attachment.objects.order_by("pk")
        self.assertEqual((one.original_name, one.message, one.size), ("secret.txt", None, 3))
        self.assertEqual((one.content_type, one.file.read()), ("text/plain", b"one"))
        self.assertEqual((shot.original_name, shot.message.kind), ("shot.png", "note"))
        self.assertEqual(len(self.files()), 2)
        one.file.close()

    def test_again_brings_only_what_is_new(self):
        self.ticket()
        self.run_import()
        self.server.asked.clear()
        self.ticket(pk=11)
        self.assertIn("created=1 updated=0 skipped=1", self.run_import())
        self.assertEqual((Ticket.objects.count(), User.objects.count()), (2, 2))
        self.assertNotIn(
            "/api/v1/ticket_articles/by_ticket/10", [path for path, *_ in self.server.asked]
        )
        Ticket.objects.all().delete()  # on purpose, so they stay away
        self.assertIn("created=0 updated=0 skipped=2", self.run_import())

    def test_a_dry_run_leaves_nothing(self):
        file = self.file(1, "a.txt")
        self.ticket(self.article(sender="Customer", created_by_id=3, attachments=[file]))
        self.assertIn("created=1", self.run_import(dry_run=True))
        self.assertEqual((Ticket.objects.count(), ExternalRecord.objects.count()), (0, 0))
        self.assertEqual((User.objects.count(), self.files()), (1, []))

    def test_every_page_is_read(self):
        for pk in range(10, 15):
            self.ticket(pk=pk)
        self.assertIn("created=5", self.run_import())

    def test_nobody_hears_of_it(self):
        Webhook.objects.create(name="All", url="https://hook.example/", organization=self.home)
        Inbox.objects.create(
            name="Help", email_address="help@us.example", active=True, organization=self.home
        )
        self.ticket(
            self.article(id=1, sender="Customer", created_by_id=3),
            self.article(id=2),
            self.article(id=3, sender="Customer", created_by_id=3),
        )
        with patch("apps.tickets.events.ticket_created.send") as created:
            self.run_import()
        created.assert_not_called()
        self.assertEqual(TicketMessage.objects.count(), 3)
        for model in (OutboundEmail, WebhookDelivery, Notification):
            self.assertFalse(model.objects.exists(), model)
        self.assertEqual(mail.outbox, [])
        ticket = Ticket.objects.get()
        self.assertIsNone(ticket.resolution_due)
        # Rules that wait start counting now, not in March.
        self.assertGreater(ticket.status_changed_at, ticket.updated_at)

    def test_people_of_another_organization_are_left_alone(self):
        other = Organization.objects.create(name="Other", slug="other", ticket_key_prefix="OTH")
        cy = User.objects.create_user(
            "cy", "cy@client.example", role="customer", organization=other
        )
        self.ticket()
        self.assertIn("#22010: cy@client.example is a contact of another org", self.run_import())
        User.objects.filter(pk=cy.pk).update(role="agent")
        self.assertIn("is staff, but not of this organization", self.run_import())
        self.assertEqual((Ticket.objects.count(), ExternalRecord.objects.count()), (0, 0))
        # Into theirs it goes, and our Ann gets nothing there.
        self.assertIn("created=1", self.run_import(organization="other"))
        ticket = Ticket.objects.get()
        self.assertEqual((ticket.organization, ticket.assigned_to), (other, None))
        self.assertIn("It was Ann Lee <ann@us.example>'s", ticket.messages.get().body)

    def test_one_bad_ticket_does_not_stop_the_others(self):
        self.ticket(self.article(created_at="soon", attachments=[self.file(1, "a.txt")]))
        self.ticket(pk=11)
        self.tickets.insert(0, {"id": 9, "number": "2209"})
        out = self.run_import()
        self.assertIn("created=1 updated=0 skipped=0 errors=2", out)
        self.assertEqual((Ticket.objects.count(), self.files()), (1, []))

    def test_files_of_a_ticket_that_fails_are_removed(self):
        first = self.article(attachments=[self.file(1, "a.txt")])
        self.ticket(first, self.article(id=2, created_at="soon"))
        self.assertIn("errors=1", self.run_import())
        self.assertEqual((Attachment.objects.count(), self.files()), (0, []))

    def test_without_the_token_it_says_so(self):
        with patch.dict("os.environ", {"ZAMMAD_TOKEN": ""}):
            with self.assertRaisesMessage(CommandError, "ZAMMAD_TOKEN"):
                self.run_import()

    def test_a_refused_token_is_an_error(self):
        self.server.pages["/api/v1/tickets"] = 401
        with self.assertRaisesMessage(CommandError, "answered 401"):
            self.run_import()


class FreshdeskTests(HelpdeskCase):
    command, key = "import_freshdesk", "FRESHDESK_API_KEY"

    def setUp(self):
        super().setUp()
        self.tickets = self.server.pages["/api/v2/tickets"] = []
        # The agent's own name and address are inside.
        self.server.pages["/api/v2/agents/2"] = {
            "id": 2,
            "contact": {"email": "ann@us.example", "name": "Ann Lee"},
        }
        self.server.pages["/api/v2/contacts/3"] = {"email": "cy@client.example", "name": "Cy Lee"}

    def ticket(self, *said, pk=10, **data):
        row = {
            "id": pk,
            "subject": "Printer",
            "description_text": "It burns",
            "status": 2,
            "priority": 2,
            "source": 1,
            "requester_id": 3,
            "requester": {
                "id": 3,
                "email": "cy@client.example",
                "name": "Cy Lee",
                "mobile": 5550100,
            },
            "responder_id": 2,
            "tags": ["VPN", "office"],
            "stats": {"closed_at": None, "resolved_at": DAY.format(4)},
            "attachments": [],
            "created_at": DAY.format(1),
            "updated_at": DAY.format(5),
        } | data
        self.tickets.append({"id": pk, "updated_at": row["updated_at"]})
        self.server.pages[f"/api/v2/tickets/{pk}"] = row
        self.server.pages[f"/api/v2/tickets/{pk}/conversations"] = list(said)

    def said(self, **data):
        return {
            "body_text": "Hi",
            "incoming": False,
            "private": False,
            "source": 0,
            "user_id": 2,
            "created_at": DAY.format(2),
            "attachments": [],
        } | data

    def test_a_ticket_with_its_conversation(self):
        self.ticket(
            self.said(),
            self.said(incoming=True, user_id=3, body_text="Yes"),
            self.said(private=True, source=2, body_text="Call them"),
            self.said(user_id=77, from_email="old@us.example"),
        )
        self.assertEqual(self.run_import(), "created=1 updated=0 skipped=0 errors=0\n")
        ticket = Ticket.objects.get()
        self.assertEqual((ticket.description, ticket.tag_list), ("It burns", ["office", "vpn"]))
        self.assertEqual((ticket.assigned_to, ticket.source), (self.ann, "email"))
        self.assertEqual(ticket.created_by.email, "cy@client.example")
        said = ticket.messages.exclude(kind="system").order_by("pk")
        self.assertEqual(
            [(row.kind, row.author_display, row.body, row.is_public) for row in said],
            [
                ("reply", "ann", "Hi", True),
                ("incoming_email", "Cy Lee", "Yes", True),
                ("note", "ann", "Call them", False),
                ("outgoing_email", "old@us.example", "Hi", True),
            ],
        )
        self.assertEqual({asked[2] for asked in self.server.asked}, {"Basic czNjcmV0Olg="})
        first = self.server.asked[0][1]
        self.assertEqual(first["updated_since"], "2000-01-01T00:00:00Z")

    def test_statuses_and_priorities(self):
        expected = {
            (2, 1): ("open", "low"),
            (3, 2): ("pending", "medium"),
            (4, 3): ("resolved", "high"),
            (5, 4): ("closed", "critical"),
            (7, 9): ("open", "medium"),
        }
        for pk, (status, priority) in enumerate(expected, start=20):
            self.ticket(pk=pk, status=status, priority=priority)
        self.run_import()
        rows = Ticket.objects.order_by("pk").values_list("status", "priority")
        self.assertEqual(list(rows), list(expected.values()))
        day = datetime(2026, 3, 4, 10, tzinfo=UTC)
        self.assertEqual(Ticket.objects.get(status="resolved").closed_at, day)
        last = TicketMessage.objects.filter(kind="system").latest("pk")
        self.assertIn("Its status there was number 7", last.body)

    def test_files_are_fetched_without_the_key(self):
        def file(url, **size):
            return {"name": "a.txt", "content_type": "text/plain", "attachment_url": url} | size

        self.ticket(
            self.said(attachments=[file("https://cdn.example/b", size=1)]),
            attachments=[
                file("https://cdn.example/a", file_size=3),
                file("https://cdn.example/big", file_size=51),
                file(f"{self.url}/inside", size=3),
            ],
        )
        with patch.object(Site, "_read", autospec=True, side_effect=Site._read) as read:
            real = read.side_effect

            def answer(site, url, headers, limit, allow_private):
                if "cdn.example" in url:
                    self.assertEqual((headers, allow_private), ({}, False))
                    return b"one"
                return real(site, url, headers, limit, allow_private)

            read.side_effect = answer
            out = self.run_import()
        self.assertIn("a.txt is too large", out)
        self.assertIn("a.txt was left out: its address is not https", out)
        self.assertEqual(
            [row.message is None for row in Attachment.objects.order_by("pk")], [True, False]
        )
        self.assertNotIn("/inside", [path for path, *_ in self.server.asked])

    def test_a_file_on_this_servers_own_network_is_refused(self):
        site = Site(self.url, {}, allow_http=True)
        with self.assertRaisesMessage(Gone, "private address"):
            site.file_elsewhere("https://127.0.0.1/x", 10)

    def test_again_brings_nothing_twice(self):
        self.ticket(self.said())
        self.run_import()
        self.assertIn("created=0 updated=0 skipped=1", self.run_import())
        self.assertEqual(Ticket.objects.count(), 1)

    def test_the_list_goes_on_after_the_last_page(self):
        for pk in range(10, 17):
            self.ticket(pk=pk, updated_at=f"2026-03-01T10:00:{pk}Z")
        # As Freshdesk does: only what changed at that time or later.
        everything = list(self.tickets)
        get = Site.get

        def listed(site, path, **query):
            if path == "api/v2/tickets":
                since = query["updated_since"]
                self.server.pages["/api/v2/tickets"] = [
                    row for row in everything if row["updated_at"] >= since
                ]
            return get(site, path, **query)

        with (
            patch("apps.imports.helpdesks.freshdesk.MAX_PAGES", 2),
            patch.object(Site, "get", listed),
        ):
            self.assertIn("created=7 updated=0 skipped=0", self.run_import())

    def test_a_list_that_breaks_off_is_reported(self):
        self.ticket()
        get = Site.get

        def listed(site, path, **query):
            if path == "api/v2/tickets" and query["page"] == 2:
                raise HelpdeskError("api/v2/tickets answered 500")
            return get(site, path, **query)

        with patch.object(Site, "get", listed):
            out = self.run_import()
        self.assertIn("created=1", out)
        self.assertIn("list: api/v2/tickets answered 500. Run it again for the rest.", out)


class SiteTests(HelpdeskCase):
    def site(self, **headers):
        return Site(self.url, headers, allow_http=True)

    def test_the_address_is_checked(self):
        for url in ("help.example.com", "ftp://x.example", "https://", "https://a:b@x.example"):
            with self.subTest(url), self.assertRaises(HelpdeskError):
                Site(url, {})
        with self.assertRaisesMessage(HelpdeskError, "--allow-http"):
            Site("http://x.example", {})

    def test_it_waits_as_long_as_it_is_told(self):
        self.server.pages["/x"], self.server.busy = {"a": 1}, [429, 503]
        self.server.busy = [429, 503]
        self.assertEqual(self.site().get("x"), {"a": 1})
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [7, 7])
        self.server.busy = [429] * 9
        with self.assertRaisesMessage(HelpdeskError, "answered 429"):
            self.site().get("x")

    def test_the_key_does_not_follow_a_redirect(self):
        self.server.pages["/x"] = 302
        with self.assertRaisesMessage(HelpdeskError, "answered 302"):
            self.site(Authorization="key").get("x")

    def test_a_page_that_is_no_json(self):
        self.server.pages["/x"] = b"<html>"
        with self.assertRaisesMessage(HelpdeskError, "not JSON"):
            self.site().get("x")

    def test_names_of_files(self):
        for name, plain in {
            "../../etc/passwd": "passwd",
            "C:\\temp\\a.txt": "a.txt",
            "..": "file",
            "": "file",
            "a\x00\nb.txt": "ab.txt",
        }.items():
            self.assertEqual(_plain_name(name), plain)
