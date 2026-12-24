"""Scheduled report email: when a report next runs, and queueing the due ones.

The scheduler (or a cron of ``send_scheduled_reports``) calls
``send_due_reports``, which puts one email per recipient in the outbox: an
HTML body with a CSV of every card attached. ``process_outbox`` sends them
from the default inbox and retries failures, like all of Jackil's mail.
"""

import logging
from datetime import datetime, timedelta
from datetime import time as dtime

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone
from django.utils.html import escape
from django.utils.text import slugify

from apps.accounts.models import User
from apps.inbox.email_service import is_own_inbox
from apps.inbox.models import Inbox, OutboundEmail
from apps.reports.compute import csv_for
from apps.reports.models import ReportSchedule
from apps.reports.widgets import REPORT_WIDGETS
from apps.tenancy.access import in_organization

logger = logging.getLogger(__name__)

#: Fallback hour when a schedule somehow has none saved.
DEFAULT_HOUR = 7
MAX_RECIPIENTS = 20


def next_run(schedule, now=None):
    """The next fire time for *schedule* strictly after *now*, in ``TIME_ZONE``.

    Advancing past a send always lands later than ``now``, so a schedule can
    never stay due inside the slot it just fired in.
    """
    if now is None:
        now = timezone.now()
    hour = schedule.hour if schedule.hour is not None else DEFAULT_HOUR
    local = timezone.localtime(now)
    weekly = schedule.cadence == ReportSchedule.Cadence.WEEKLY
    weekday = schedule.weekday if weekly and schedule.weekday is not None else local.weekday()
    horizon = 8 if weekly else 2

    for offset in range(horizon):
        day = (local + timedelta(days=offset)).date()
        if weekly and day.weekday() != weekday:
            continue
        candidate = timezone.make_aware(datetime.combine(day, dtime(hour, 0)), local.tzinfo)
        if candidate > now:
            return candidate
    return now + timedelta(days=1)


def send_due_reports(now=None) -> int:
    """Queue the email of every schedule due at *now*; return how many went in.

    Queueing and moving on to the next slot are one transaction per schedule:
    a slot is mailed once, and one that fails stays due without holding up or
    undoing the others.
    """
    if now is None:
        now = timezone.now()
    due_ids = list(
        ReportSchedule.objects.filter(
            active=True, next_run_at__isnull=False, next_run_at__lte=now
        ).values_list("pk", flat=True)
    )
    sent = 0
    for pk in due_ids:
        try:
            with transaction.atomic():
                # Re-check under the lock: a concurrent sweep may have
                # advanced or deactivated this row while we queued it.
                schedule = (
                    ReportSchedule.objects.select_for_update(of=("self",))
                    .select_related("report__owner")
                    .filter(pk=pk, active=True, next_run_at__lte=now)
                    .first()
                )
                if schedule is None:
                    continue
                if _retire_if_owner_gone(schedule):
                    continue
                if _deliver(schedule):
                    schedule.last_sent_at = now
                    sent += 1
                schedule.next_run_at = next_run(schedule, now)
                schedule.save(update_fields=["last_sent_at", "next_run_at"])
        except Exception:
            logger.exception("Report schedule %s failed; it stays due.", pk)
    return sent


def split_recipients(raw):
    """The addresses an owner typed, trimmed and de-duplicated, in order."""
    out = []
    for chunk in str(raw or "").replace(";", ",").replace("\n", ",").split(","):
        address = chunk.strip()
        if address and address not in out:
            out.append(address)
    return out


def refused_recipients(raw):
    """The typed addresses a report may not go to: not an email address, or the
    account of a customer, who may not see reports in Jackil either."""
    return [
        address
        for address in split_recipients(raw)
        if not _is_email(address)
        or User.objects.filter(email__iexact=address, role="customer").exists()
    ]


def _is_email(address) -> bool:
    try:
        validate_email(address)
    except ValidationError:
        return False
    return True


def _retire_if_owner_gone(schedule) -> bool:
    """Deactivate and report *schedule* when its report's owner can no longer send."""
    owner = schedule.report.owner
    if (
        owner.is_active
        and owner.role in ReportSchedule.OWNER_ROLES
        and in_organization(owner, schedule.report.organization_id)
    ):
        return False
    schedule.active = False
    schedule.save(update_fields=["active"])
    logger.warning(
        "Deactivated report schedule %s: owner %s is no longer an active agent or admin there.",
        schedule.pk,
        owner.pk,
    )
    return True


def _deliver(schedule) -> bool:
    """Queue one schedule's email; False when there is nobody to send it to."""
    report = schedule.report
    inbox = Inbox.get_default(report.organization)
    if inbox is None:
        logger.warning("Report schedule %s skipped: no inbox is set up to send from.", schedule.pk)
        return False
    # Checked again: an address may have become a customer's since it was saved.
    refused = set(refused_recipients(schedule.recipients))
    recipients = [
        address
        for address in split_recipients(schedule.recipients)
        if address not in refused and not is_own_inbox(address)
    ]
    if not recipients:
        logger.warning("Report schedule %s skipped: no valid recipients.", schedule.pk)
        return False
    text_body, html_body, attachments = _render_body(schedule)
    for address in recipients:
        OutboundEmail.objects.create(
            inbox=inbox,
            to_addr=address,
            subject=" ".join(f"Scheduled report: {report.name}".split())[:255],
            body=text_body,
            html_body=html_body,
            attachments=attachments,
            # RFC 3834: tells autoresponders not to answer.
            headers={"Auto-Submitted": "auto-generated"},
        )
    return True


def _render_body(schedule):
    """The (text body, HTML body, attachments) for one report."""
    report = schedule.report
    owner = report.owner
    titles = []
    attachments = []
    for index, card in enumerate(report.widgets or []):
        kind = card.get("kind") if isinstance(card, dict) else None
        entry = REPORT_WIDGETS.get(kind)
        if entry is None:
            continue
        title = (card.get("title") or entry["title"]).strip() or entry["title"]
        try:
            data = csv_for(report, index, owner)
        except Exception:
            logger.exception("Could not build CSV for card %s of report %s.", index, report.pk)
            continue
        # Numbered, because two cards may have the same title.
        name = f"{len(attachments) + 1:02d}-{slugify(title) or kind}.csv"
        attachments.append([name, data, "text/csv"])
        titles.append(title)

    intro = f"Here is the report “{report.name}” for the last {report.range_days} days."
    text_body = f"{intro}\n\nAttached as CSV:\n" + "\n".join(f"- {t}" for t in titles)
    list_html = "".join(f"<li>{escape(t)}</li>" for t in titles)
    html_body = (
        f"<p>Here is the report <strong>{escape(report.name)}</strong> "
        f"for the last {escape(str(report.range_days))} days.</p>"
        f"<p>Attached as CSV:</p><ul>{list_html}</ul>"
    )
    return text_body, html_body, attachments
