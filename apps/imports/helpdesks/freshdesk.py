"""Tickets from Freshdesk.

https://developers.freshdesk.com/api/ (v2), read on 22 December 2026. The key
belongs to an agent and sees the tickets that agent sees."""

import base64

from decouple import config

from . import NOBODY, Case, File, Gone, HelpdeskError, Message, Person
from .site import Site, size_of, when

SOURCE = "freshdesk"
PER_PAGE = 100
#: Freshdesk stops there. The list goes on from the last ticket's change.
MAX_PAGES = 300
#: Without a date it lists the last 30 days only.
BEGINNING = "2000-01-01T00:00:00Z"
STATUSES = {2: "open", 3: "pending", 4: "resolved", 5: "closed"}
PRIORITIES = {1: "low", 2: "medium", 3: "high", 4: "critical"}
SOURCES = {1: "email", 3: "phone", 10: "email"}


class Client:
    source = SOURCE

    def __init__(self, url, allow_http=False):
        key = config("FRESHDESK_API_KEY", default="")
        if not key:
            raise HelpdeskError("Set FRESHDESK_API_KEY to the API key of an agent.")
        login = base64.b64encode(f"{key}:X".encode()).decode()
        self.site = Site(url, {"Authorization": f"Basic {login}"}, allow_http=allow_http)
        self.agents, self.contacts = {}, {}

    def tickets(self):
        """``(id, number, row)`` of every ticket that is not spam or deleted."""
        since, page, seen = BEGINNING, 1, set()
        while rows := self.site.get(
            "api/v2/tickets",
            updated_since=since,
            order_by="updated_at",
            order_type="asc",
            per_page=PER_PAGE,
            page=page,
        ):
            for row in rows:
                if row["id"] not in seen:
                    seen.add(row["id"])
                    yield row["id"], row["id"], row
            page += 1
            if page > MAX_PAGES:
                if rows[-1]["updated_at"] == since:
                    raise HelpdeskError("More tickets changed in one second than Freshdesk lists.")
                since, page = rows[-1]["updated_at"], 1

    def read(self, row):
        # Its files are not in the list.
        pk = int(row["id"])
        row = self.site.get(f"api/v2/tickets/{pk}", include="requester,stats")
        stats, status = row.get("stats") or {}, row.get("status")
        asked = row.get("requester") or {}
        requester = _person(asked) if asked else self._contact(row.get("requester_id"))
        case = Case(
            number=str(pk),
            title=row.get("subject") or "",
            status=STATUSES.get(status, "open"),
            priority=PRIORITIES.get(row.get("priority"), "medium"),
            source=SOURCES.get(row.get("source"), "web"),
            requester=requester,
            owner=self._agent(row.get("responder_id")),
            created_at=when(row["created_at"]),
            updated_at=when(row["updated_at"]),
            closed_at=when(stats.get("closed_at")) or when(stats.get("resolved_at")),
            tags=[str(tag) for tag in row.get("tags") or []],
        )
        if status not in STATUSES:
            case.remarks.append(f"Its status there was number {status}.")
        first = Message(
            author=requester,
            body=row.get("description_text") or "",
            created_at=case.created_at,
            files=_files(row),
        )
        case.messages = [first, *(self._message(said, row) for said in self._conversation(pk))]
        return case

    def content(self, file, limit):
        # A signed address at a file store, which must not get the key.
        return self.site.file_elsewhere(file.url, limit)

    def _conversation(self, pk):
        page = 1
        while rows := self.site.get(
            f"api/v2/tickets/{pk}/conversations", per_page=PER_PAGE, page=page
        ):
            yield from sorted(rows, key=lambda row: row["created_at"])
            page += 1

    def _message(self, said, ticket):
        staff = said.get("incoming") is not True
        pk = said.get("user_id")
        author = self._agent(pk) if staff else self._contact(pk)
        if author == NOBODY:
            author = Person(name=said.get("from_email") or "Freshdesk")
        return Message(
            author=author,
            body=said.get("body_text") or "",
            created_at=when(said["created_at"]),
            staff=staff,
            private=said.get("private") is not False,
            emailed=said.get("source") == 0,
            files=_files(said),
        )

    def _agent(self, pk):
        return self._look_up(self.agents, "agents", pk)

    def _contact(self, pk):
        return self._look_up(self.contacts, "contacts", pk)

    def _look_up(self, known, kind, pk):
        if pk is None:
            return NOBODY
        if pk not in known:
            try:
                row = self.site.get(f"api/v2/{kind}/{int(pk)}")
            except Gone:
                row = {}
            # An agent's name and address are in its contact.
            known[pk] = _person(row.get("contact") or row)
        return known[pk]


def _person(row):
    phone = row.get("phone") or row.get("mobile") or ""
    return Person((row.get("email") or "").lower(), row.get("name") or "", str(phone))


def _files(row):
    return [
        File(
            name=file.get("name") or "",
            content_type=file.get("content_type") or "",
            # The documentation has both.
            size=size_of(file.get("size") or file.get("file_size")),
            url=file.get("attachment_url") or "",
        )
        for file in row.get("attachments") or []
    ]
