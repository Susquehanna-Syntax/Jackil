"""Writing tickets of another help desk down here, each of them once.

Nobody hears of it: no email, webhook, automation rule or SLA clock starts for
a ticket that was made elsewhere."""

import re

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.validators import validate_email
from django.db import DatabaseError, transaction

from apps.accounts.models import Department, User
from apps.imports.base import ImportReport, fitting_id
from apps.imports.models import ExternalRecord
from apps.inbox.ingest import get_or_create_requester
from apps.tenancy.access import STAFF_ROLES, staff_of
from apps.tickets.models import Attachment, Tag, Ticket, TicketMessage
from apps.tickets.services import attachment_max_size, record_system_event
from apps.tickets.signals import without_ticket_created

from . import Gone, HelpdeskError

NAMES = {"zammad": "Zammad", "freshdesk": "Freshdesk"}
#: A row that does not look like the documentation says.
MISSHAPEN = (KeyError, TypeError, AttributeError, IndexError)


def import_tickets(client, organization, dry_run=False, progress=None):
    """Bring every ticket of *client* that is not here yet. One that fails is
    reported and left out whole, so the next run tries it again."""
    report, writer = ImportReport(), Writer(client, organization, dry_run)
    done = 0
    try:
        for done, (pk, number, row) in enumerate(client.tickets(), start=1):
            writer.try_to_bring(pk, number, row, report)
            if progress and done % 100 == 0:
                progress(f"{done} tickets looked at")
    except HelpdeskError as exc:
        if not done:
            raise
        report.add_error("list", f"{exc}. Run it again for the rest.")
    for number, problem in writer.lost:
        report.add_error(f"#{number}", problem)
    return report


class Writer:
    def __init__(self, client, organization, dry_run):
        self.client, self.organization, self.dry_run = client, organization, dry_run
        self.staff = {
            user.email.lower(): user
            for user in staff_of(organization).filter(is_active=True).exclude(email="")
        }
        self.departments = {
            department.name.casefold(): department
            for department in Department.objects.for_org(organization)
        }
        #: Files that are not here, though their ticket is.
        self.lost = []

    def try_to_bring(self, pk, number, row, report):
        try:
            report.count(self.bring(pk, row))
        except (HelpdeskError, ValueError, ValidationError, DatabaseError, OSError) as exc:
            report.add_error(f"#{number}", exc)
        except MISSHAPEN as exc:
            report.add_error(f"#{number}", f"not as expected: {type(exc).__name__} {exc}")

    def bring(self, pk, row):
        # Two help desks of one kind count from 1 each.
        record = {
            "organization": self.organization,
            "source": self.client.source,
            "external_id": fitting_id(f"{self.client.site.host}:{pk}"),
            "model": "ticket",
        }
        if ExternalRecord.objects.filter(**record).exists():
            return "skipped"
        # All of the reading first: a slow answer must not hold a transaction open.
        case = self.client.read(row)
        lost = self._fetch(case)
        stored = []
        try:
            with transaction.atomic():
                ticket = self._save(case, lost, stored)
                ExternalRecord.objects.create(**record, object_id=ticket.pk)
                if self.dry_run:
                    transaction.set_rollback(True)
        except BaseException:
            for file in stored:
                file.storage.delete(file.name)
            raise
        self.lost += [(case.number, problem) for problem in lost]
        return "created"

    def _fetch(self, case):
        """Load the files of *case*, and say which cannot come along."""
        limit, lost = attachment_max_size(), []
        for message in case.messages:
            kept = []
            for file in message.files:
                file.name = _plain_name(file.name)
                if file.size > limit:
                    lost.append(f"{file.name} is too large and was left out")
                    continue
                try:
                    if not self.dry_run:
                        file.content = self.client.content(file, limit)
                except Gone as exc:
                    lost.append(f"{file.name} was left out: {exc}")
                else:
                    kept.append(file)
            message.files = kept
        return lost

    def _save(self, case, lost, stored):
        requester = self._requester(case.requester)
        messages = list(case.messages)
        # The customer reads the description, so a private note cannot be it.
        opening = messages.pop(0) if messages and not messages[0].private else None
        name = NAMES[self.client.source]
        with without_ticket_created():
            ticket = Ticket.objects.create(
                organization=self.organization,
                title=(" ".join(case.title.split()) or f"{name} #{case.number}")[:255],
                description=opening.body if opening else "",
                status=case.status,
                priority=case.priority,
                source=case.source,
                created_by=requester,
                requester_email=requester.email if requester else "",
                assigned_to=self.staff.get(case.owner.email),
                department=self.departments.get(case.department.casefold()),
            )
        if ticket.assigned_to:
            ticket.assigned_users.add(ticket.assigned_to)  # what the ticket list shows
        if case.tags:
            ticket.tags.set(Tag.from_text(",".join(case.tags)))
        if opening:
            self._attach(ticket, None, opening, requester, stored)
        for message in messages:
            self._say(ticket, message, requester, stored)
        record_system_event(ticket, None, self._note(case, lost, requester))
        done = case.status in ("resolved", "closed")
        answers = [m.created_at for m in messages if m.staff and not m.private]
        # Past save(), which writes today. status_changed_at stays: rules that
        # wait for hours in a status count from the day of the import.
        Ticket.objects.filter(pk=ticket.pk).update(
            created_at=case.created_at,
            updated_at=case.updated_at,
            closed_at=(case.closed_at or case.updated_at) if done else None,
            first_responded_at=min(answers, default=None),
        )
        return ticket

    def _note(self, case, lost, requester):
        parts = [f"Imported from {NAMES[self.client.source]}, where it was #{case.number}."]
        if requester is None and str(case.requester):
            parts.append(f"Asked by {case.requester}.")
        if case.owner.email and case.owner.email not in self.staff:
            parts.append(f"It was {case.owner}'s.")
        parts += case.remarks + [f"{problem}." for problem in lost]
        return " ".join(parts)

    def _requester(self, person):
        if not person.email:
            return None
        validate_email(person.email)
        known = User.objects.filter(email__iexact=person.email).first()
        if known is None:
            known = get_or_create_requester(person.email, person.name, self.organization)
            if person.phone:
                known.phone = person.phone[:20]
                known.save(update_fields=["phone"])
        elif known.role in STAFF_ROLES:
            if not staff_of(self.organization).filter(pk=known.pk).exists():
                raise ValueError(f"{person.email} is staff, but not of this organization")
        elif known.organization_id != self.organization.pk:
            raise ValueError(f"{person.email} is a contact of another organization")
        return known

    def _author(self, message, requester):
        """The account that said it. What a customer wrote is never put down to
        one of our staff, whatever address it came from."""
        email = message.author.email
        if message.staff:
            return self.staff.get(email)
        if requester and email == requester.email.lower():
            return requester
        customers = User.objects.filter(role="customer", organization=self.organization)
        return customers.filter(email__iexact=email).first() if email else None

    def _say(self, ticket, message, requester, stored):
        author = self._author(message, requester)
        body = message.body
        if message.private:
            kind = "note"
            if author is None:
                # A note without an account would be a deleted user's.
                body = f"{message.author}:\n\n{body}"
        elif message.staff:
            kind = "reply" if author else "outgoing_email"
        else:
            kind = "incoming_email"
        row = TicketMessage.objects.create(
            organization=self.organization,
            ticket=ticket,
            author=author,
            kind=kind,
            body=body,
            is_public=not message.private,
            from_email="" if author and kind == "reply" else str(message.author)[:255],
            # Only of mail that came in, to know it again if it is still in a
            # mailbox. Of ours it would let whoever guesses it write here.
            message_id=_message_id(message) if kind == "incoming_email" else "",
            created_at=message.created_at,
        )
        self._attach(ticket, row, message, author, stored)

    def _attach(self, ticket, row, message, author, stored):
        for file in message.files:
            if self.dry_run:
                continue
            saved = Attachment(
                organization=self.organization,
                ticket=ticket,
                message=row,
                original_name=file.name,
                content_type=file.content_type[:120],
                size=len(file.content),
                uploaded_by=author,
                created_at=message.created_at,
            )
            saved.file.save(file.name, ContentFile(file.content), save=False)
            # Before the row: that one may still be refused.
            stored.append(saved.file)
            saved.save()


def _plain_name(name):
    """The last part of a file's name, without what could make it a path."""
    name = re.split(r"[/\\]", "".join(c for c in name if c.isprintable()))[-1].strip(" .")
    return name[-255:] or "file"


def _message_id(message):
    known = len(message.message_id) <= 255 and message.message_id
    return known if known and message.emailed else ""
