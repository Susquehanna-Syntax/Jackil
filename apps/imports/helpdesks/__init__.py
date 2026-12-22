"""Tickets from another help desk, read from its API.

``zammad.py`` and ``freshdesk.py`` turn what they find into the shapes below,
and ``save.py`` writes those down here."""

from dataclasses import dataclass, field
from datetime import datetime


class HelpdeskError(Exception):
    """The other help desk could not be read."""


class Gone(HelpdeskError):
    """What was asked for is not there, or not for this key."""


@dataclass(frozen=True)
class Person:
    email: str = ""
    name: str = ""
    phone: str = ""

    def __str__(self):
        return (
            f"{self.name} <{self.email}>" if self.name and self.email else self.name or self.email
        )


NOBODY = Person()


@dataclass
class File:
    name: str
    content_type: str
    size: int
    #: Where it is. Fetched only when it will be kept.
    url: str
    content: bytes = b""


@dataclass
class Message:
    author: Person
    body: str
    created_at: datetime
    staff: bool = False
    private: bool = False
    emailed: bool = False
    message_id: str = ""
    files: list[File] = field(default_factory=list)


@dataclass
class Case:
    """One ticket over there."""

    number: str
    title: str
    status: str
    priority: str
    source: str
    requester: Person
    owner: Person
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None = None
    department: str = ""
    tags: list[str] = field(default_factory=list)
    #: The first one is the description, unless it is private.
    messages: list[Message] = field(default_factory=list)
    #: What has no counterpart here, for a note on the ticket.
    remarks: list[str] = field(default_factory=list)
