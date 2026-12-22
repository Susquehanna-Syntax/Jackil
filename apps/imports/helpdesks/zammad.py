"""Tickets from Zammad.

https://docs.zammad.org/en/latest/api/intro.html, read on 22 December 2026. The
token needs the ``ticket.agent`` permission and sees the groups its user sees."""

from decouple import config

from apps.inbox.ingest import html_to_text

from . import NOBODY, Case, File, Gone, HelpdeskError, Message, Person
from .site import Site, size_of, when

SOURCE = "zammad"
PER_PAGE = 100
STATUSES = {
    "new": "open",
    "open": "open",
    "pending reminder": "pending",
    "pending close": "pending",
    "closed": "closed",
    "merged": "closed",
}
#: They are called "1 low", "2 normal" and "3 high".
PRIORITIES = {"1": "low", "2": "medium", "3": "high"}
SOURCES = {"email": "email", "phone": "phone"}


class Client:
    source = SOURCE

    def __init__(self, url, allow_http=False):
        token = config("ZAMMAD_TOKEN", default="")
        if not token:
            raise HelpdeskError("Set ZAMMAD_TOKEN to an access token of an agent.")
        headers = {"Authorization": f"Token token={token}"}
        self.site = Site(url, headers, allow_http=allow_http)
        self.people = {}

    def tickets(self):
        """``(id, number, row)`` of every ticket."""
        page = 1
        # Zammad may give fewer than asked for, so only an empty page is the end.
        while rows := self.site.get("api/v1/tickets", expand="true", page=page, per_page=PER_PAGE):
            for row in rows:
                yield row["id"], row["number"], row
            page += 1

    def read(self, row):
        state, priority = row.get("state") or "", row.get("priority") or ""
        case = Case(
            number=row["number"],
            title=row.get("title") or "",
            status=STATUSES.get(state, "open"),
            priority=PRIORITIES.get(priority[:1], "medium"),
            source=SOURCES.get(row.get("create_article_type"), "web"),
            requester=self._person(row.get("customer_id")),
            owner=self._person(row.get("owner_id")),
            created_at=when(row["created_at"]),
            updated_at=when(row["updated_at"]),
            closed_at=when(row.get("close_at")),
            department=row.get("group") or "",
        )
        if state not in STATUSES:
            case.remarks.append(f"Its state there was “{state}”.")
        articles = self.site.get(
            f"api/v1/ticket_articles/by_ticket/{int(row['id'])}", expand="true"
        )
        case.messages = [self._message(article) for article in articles]
        return case

    def content(self, file, limit):
        return self.site.file(file.url, limit)

    def _message(self, article):
        body = article.get("body") or ""
        if article.get("content_type") == "text/html":
            body = html_to_text(body)
        staff = article.get("sender") != "Customer"
        # Not From: anybody can write that. On behalf of somebody it is
        # origin_by_id who said it.
        author = self._person(article.get("origin_by_id") or article.get("created_by_id"))
        if author == NOBODY:
            author = Person(name=article.get("from") or "Zammad")
        files = (article.get("attachments") or []) + (article.get("inline_attachments") or [])
        return Message(
            author=author,
            body=body,
            created_at=when(article["created_at"]),
            staff=staff,
            private=article.get("internal") is not False,
            emailed=article.get("type") == "email",
            message_id=article.get("message_id") or "",
            files=[self._file(article, file) for file in files],
        )

    def _file(self, article, file):
        about = file.get("preferences") or {}
        ids = [int(number) for number in (article["ticket_id"], article["id"], file["id"])]
        return File(
            name=file.get("filename") or "",
            content_type=about.get("Mime-Type") or about.get("Content-Type") or "",
            size=size_of(file.get("size")),
            url="api/v1/ticket_attachment/{}/{}/{}".format(*ids),
        )

    def _person(self, pk):
        # 1 is Zammad itself: the owner of what nobody has.
        if pk in (None, 1):
            return NOBODY
        if pk not in self.people:
            try:
                row = self.site.get(f"api/v1/users/{int(pk)}")
            except Gone:
                row = {}
            name = f"{row.get('firstname') or ''} {row.get('lastname') or ''}".strip()
            phone = row.get("phone") or row.get("mobile") or ""
            self.people[pk] = Person((row.get("email") or "").lower(), name, phone)
        return self.people[pk]
