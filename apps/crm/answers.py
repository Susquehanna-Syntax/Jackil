"""Sending a quote to the client, and what follows from the answer."""

import base64
import hashlib
import re
import secrets

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.inbox.models import Inbox
from apps.notifications.email import queue_mail, render_notice
from apps.projects.models import Project
from apps.projects.service import add_project
from apps.tenancy.access import staff_of
from apps.tenancy.addresses import mailed_url
from apps.tenancy.models import Organization

from .deals import move
from .models import CompanyProfile, CrmSettings, Quote, QuoteAnswer, Stage
from .notices import tell
from .quotes import locked, mark_sent, replaced_by


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def by_token(token):
    """The quote whose link this is, or None."""
    rows = Quote.objects.select_related("organization", "contact", "answer")
    return rows.filter(token_hash=token_hash(token)).first()


def closed_because(quote):
    """Why *quote* cannot be answered now: "" when it can."""
    if quote.status in (Quote.ACCEPTED, Quote.DECLINED):
        return quote.status
    if replaced_by(quote):
        return "replaced"
    if quote.status == Quote.EXPIRED or quote.valid_until < timezone.localdate():
        return "expired"
    return "" if quote.status == Quote.SENT else "draft"


@transaction.atomic
def send(quote):
    """Email the quote to its contact with a link to answer it. Doing that again
    sends a new link, and the old one stops working."""
    quote = locked(quote, Quote.DRAFT, Quote.SENT)
    contact = quote.contact
    if contact is None or not contact.is_active or not contact.email:
        raise ValidationError("Choose a contact with an email address first.")
    if quote.status == Quote.DRAFT:
        quote = mark_sent(quote)
    why = closed_because(quote)
    if why:
        raise ValidationError(f"This quote is {why} already.")
    token = secrets.token_urlsafe(32)
    quote.token_hash = token_hash(token)
    quote.save(update_fields=["token_hash", "updated_at"])
    ours = CrmSettings.get_solo().name
    subject, body = render_notice(
        "quote",
        {
            "quote": quote,
            "contact": contact,
            "ours": ours,
            "url": mailed_url(quote.organization, "quotes:quote", token=token),
        },
    )
    # From the consultancy's own inbox: a client's is for its customers.
    inbox = Inbox.get_default(Organization.default())
    if inbox is None:
        raise ValidationError("There is no inbox to send it from. Add one in Settings first.")
    content = "base64:" + base64.b64encode(bytes(quote.pdf)).decode()
    row = queue_mail(
        inbox,
        contact.email,
        subject,
        body,
        attachments=[[quote.file_name, content, "application/pdf"]],
        private=True,
    )
    if row is None:
        raise ValidationError("The contact's address is one of our own inboxes.")
    return quote


@transaction.atomic
def answer(quote, *, accepted, name, reason="", user=None, by_staff=False, ip=None, agent=""):
    """Write down the client's decision, once, and do what follows from it."""
    quote = locked(quote, Quote.SENT)
    why = closed_because(quote)
    if why:
        raise ValidationError(f"This quote is {why} already.")
    quote.status = Quote.ACCEPTED if accepted else Quote.DECLINED
    QuoteAnswer.objects.create(
        quote=quote,
        accepted=accepted,
        name=name,
        reason=reason,
        pdf_sha256=hashlib.sha256(bytes(quote.pdf)).hexdigest(),
        ip=ip,
        user_agent=agent[:300],
        user=user,
        by_staff=by_staff,
    )
    if accepted:
        _accepted(quote, user)
    quote.save()
    _tell_owners(quote, name, user)
    return quote


def _accepted(quote, user):
    deal = quote.deal
    if deal and deal.stage.kind != Stage.WON:
        won = Stage.objects.filter(pipeline=deal.stage.pipeline_id, kind=Stage.WON).first()
        if won:
            move(deal, won, user)
    CompanyProfile.objects.filter(organization=quote.organization_id).exclude(
        status="client"
    ).update(status="client", updated_at=timezone.now())
    if quote.starts_project:
        quote.project = add_project(
            project_key(quote.organization),
            quote.title[:160],
            organization=quote.organization,
            description=f"From quote {quote.name}.",
            lead=quote.created_by,
        )


def project_key(organization):
    """A free project key from the company's ticket prefix: ACME, then ACME2, ..."""
    base = re.sub(r"[^A-Z0-9]", "", organization.ticket_key_prefix.upper())[:7]
    base = base if re.match(r"[A-Z][A-Z0-9]", base) else "CO"
    taken = set(Project.objects.filter(key__startswith=base).values_list("key", flat=True))
    key, n = base, 1
    while key in taken:
        n += 1
        key = f"{base}{n}"
    return key


def _tell_owners(quote, name, user):
    owners = {quote.created_by_id, quote.deal.owner_id if quote.deal else None}
    owners -= {None, user.pk if user else None}
    text = f"{name} {quote.status} quote {quote.name}: {quote.title}"
    page = ("crm:quote_detail", {"pk": quote.pk})
    # Not somebody who has left the company's team since.
    for person in staff_of(quote.organization).filter(pk__in=owners, is_active=True):
        tell(person, text, "quote_answer", quote.organization, page, {"quote": quote})
