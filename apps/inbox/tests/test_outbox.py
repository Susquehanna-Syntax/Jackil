import io
import smtplib
from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import User
from apps.inbox.email_service import (
    RETRY_DELAYS,
    deliver_outbound,
    process_due,
    send_ticket_reply,
)
from apps.inbox.models import Inbox, OutboundEmail
from apps.tickets.models import Ticket, TicketMessage

SEND_FAIL = patch.object(
    EmailMultiAlternatives, "send", side_effect=smtplib.SMTPException("relay down")
)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class OutboxTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("agent1", "agent1@example.com", "test")
        self.inbox = Inbox.objects.create(
            name="Support",
            email_address="support@acme.com",
            is_default=True,
            active=True,
            signature="-- Team",
        )
        self.ticket = Ticket.objects.create(
            title="Printer on fire",
            description="It burns",
            created_by=self.user,
            requester_email="cust@example.com",
        )
        self.msg = TicketMessage.objects.create(
            ticket=self.ticket,
            author=self.user,
            kind="reply",
            body="We unplugged it.",
            is_public=True,
        )

    def _reply(self):
        self.assertTrue(send_ticket_reply(self.msg))
        return OutboundEmail.objects.get()

    def test_reply_is_queued_not_sent(self):
        with patch.object(EmailMultiAlternatives, "send") as sent:
            result = send_ticket_reply(self.msg)
        self.assertTrue(result)
        sent.assert_not_called()
        self.assertEqual(OutboundEmail.objects.count(), 1)
        row = OutboundEmail.objects.get()
        self.assertEqual(row.status, "queued")
        self.assertEqual(row.to_addr, "cust@example.com")
        self.msg.refresh_from_db()
        self.assertEqual(self.msg.email_status, "queued")
        self.assertEqual(len(mail.outbox), 0)

    def test_message_id_stored_at_enqueue(self):
        row = self._reply()
        self.msg.refresh_from_db()
        self.assertEqual(self.msg.message_id, row.headers["Message-ID"])
        self.assertTrue(self.msg.message_id)

    def test_process_due_sends_and_marks_sent(self):
        row = self._reply()
        counts = process_due()
        self.assertEqual(counts, {"sent": 1, "retried": 0, "dead": 0})
        row.refresh_from_db()
        self.assertEqual(row.status, "sent")
        self.assertIsNotNone(row.sent_at)
        self.assertEqual(row.attempts, 1)
        self.msg.refresh_from_db()
        self.assertEqual(self.msg.email_status, "sent")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["cust@example.com"])
        self.assertIn("We unplugged it.", mail.outbox[0].body)
        self.assertIn("-- Team", mail.outbox[0].body)
        expected_reply_to = f"support+t-{self.ticket.reply_token}@acme.com"
        self.assertEqual(mail.outbox[0].extra_headers["Reply-To"], expected_reply_to)

    def test_failure_schedules_retry_with_backoff(self):
        row = self._reply()
        t0 = timezone.now()
        with SEND_FAIL:
            counts = process_due(now=t0)
        self.assertEqual(counts, {"sent": 0, "retried": 1, "dead": 0})
        row.refresh_from_db()
        self.assertEqual(row.attempts, 1)
        self.assertEqual(row.status, "queued")
        self.assertEqual(row.next_attempt_at, t0 + timedelta(seconds=RETRY_DELAYS[0]))
        self.assertIn("relay down", row.last_error)
        self.assertEqual(len(mail.outbox), 0)

    def test_row_not_picked_up_before_due(self):
        row = self._reply()
        t0 = timezone.now()
        row.next_attempt_at = t0 + timedelta(minutes=5)
        row.save(update_fields=["next_attempt_at"])
        counts = process_due(now=t0)
        self.assertEqual(counts, {"sent": 0, "retried": 0, "dead": 0})
        self.assertEqual(len(mail.outbox), 0)
        row.refresh_from_db()
        self.assertEqual(row.status, "queued")

    def test_dead_after_max_attempts(self):
        row = self._reply()
        row.attempts = len(RETRY_DELAYS)
        row.save(update_fields=["attempts"])
        t0 = timezone.now()
        with SEND_FAIL:
            counts = process_due(now=t0)
        self.assertEqual(counts, {"sent": 0, "retried": 0, "dead": 1})
        row.refresh_from_db()
        self.assertEqual(row.status, "dead")
        self.assertEqual(row.attempts, len(RETRY_DELAYS) + 1)
        self.assertTrue(row.last_error)
        self.msg.refresh_from_db()
        self.assertEqual(self.msg.email_status, "failed")
        self.assertEqual(len(mail.outbox), 0)

    def test_no_recipient_or_no_inbox_queues_nothing(self):
        self.inbox.delete()
        self.assertFalse(send_ticket_reply(self.msg))
        self.assertEqual(OutboundEmail.objects.count(), 0)

        Inbox.objects.create(
            name="Support", email_address="support@acme.com", is_default=True, active=True
        )
        no_email = User.objects.create_user("ghost", "", "test")
        ticket = Ticket.objects.create(
            title="No sender",
            description="?",
            created_by=no_email,
            requester_email="",
        )
        msg = TicketMessage.objects.create(
            ticket=ticket, author=no_email, kind="reply", body="Hello", is_public=True
        )
        self.assertFalse(send_ticket_reply(msg))
        self.assertEqual(OutboundEmail.objects.count(), 0)

    def test_process_outbox_dry_run_sends_nothing(self):
        row = self._reply()
        out = io.StringIO()
        call_command("process_outbox", "--dry-run", stdout=out)
        self.assertIn("1 message(s) due", out.getvalue())
        self.assertEqual(len(mail.outbox), 0)
        row.refresh_from_db()
        self.assertEqual(row.status, "queued")
        self.assertEqual(row.attempts, 0)

    def test_process_outbox_command_sends(self):
        row = self._reply()
        call_command("process_outbox")
        row.refresh_from_db()
        self.assertEqual(row.status, "sent")
        self.assertEqual(len(mail.outbox), 1)

    def test_process_outbox_command_exits_cleanly_when_delivery_fails(self):
        row = self._reply()
        out = io.StringIO()
        with SEND_FAIL:
            call_command("process_outbox", stdout=out)
        row.refresh_from_db()
        self.assertEqual(row.status, "queued")
        self.assertEqual(row.attempts, 1)
        self.assertIn("retried: 1", out.getvalue())

    def test_running_twice_does_not_resend(self):
        row = self._reply()
        process_due()
        process_due()
        self.assertEqual(len(mail.outbox), 1)
        row.refresh_from_db()
        self.assertEqual(row.status, "sent")
        self.assertEqual(row.attempts, 1)

    def test_backoff_sequence_walks_every_delay(self):
        row = self._reply()
        t = timezone.now()
        with SEND_FAIL:
            for index, delay in enumerate(RETRY_DELAYS, start=1):
                process_due(now=t)
                row.refresh_from_db()
                self.assertEqual(row.attempts, index)
                self.assertEqual(row.status, "queued")
                self.assertEqual(row.next_attempt_at, t + timedelta(seconds=delay))
                t = row.next_attempt_at
            process_due(now=t)
        row.refresh_from_db()
        self.assertEqual(row.status, "dead")
        self.msg.refresh_from_db()
        self.assertEqual(self.msg.email_status, "failed")

    def test_process_outbox_rejects_a_non_positive_limit(self):
        self._reply()
        with self.assertRaises(CommandError):
            call_command("process_outbox", "--limit=-1")
        self.assertEqual(len(mail.outbox), 0)
        row = OutboundEmail.objects.get()
        self.assertEqual(row.status, "queued")
        self.assertEqual(row.attempts, 0)

    def test_message_is_not_left_queued_when_enqueueing_fails(self):
        with (
            patch.object(OutboundEmail, "save", side_effect=RuntimeError("insert failed")),
            self.assertRaises(RuntimeError),
        ):
            send_ticket_reply(self.msg)
        self.msg.refresh_from_db()
        self.assertEqual(self.msg.email_status, "")
        self.assertEqual(self.msg.message_id, "")
        self.assertEqual(OutboundEmail.objects.count(), 0)

    def test_a_row_another_worker_took_is_not_sent_again(self):
        row = self._reply()
        stale = OutboundEmail.objects.get(pk=row.pk)
        process_due()
        with patch.object(EmailMultiAlternatives, "send") as sent:
            result = deliver_outbound(stale)
        self.assertFalse(result)
        sent.assert_not_called()
        self.assertEqual(len(mail.outbox), 1)
        stale.refresh_from_db()
        self.assertEqual(stale.status, "sent")
        self.assertEqual(stale.attempts, 1)

    def test_two_workers_holding_the_same_row_send_it_once(self):
        row = self._reply()
        other = OutboundEmail.objects.get(pk=row.pk)

        def second_worker(*args, **kwargs):
            # The other worker reaches the row while this one is still talking to SMTP.
            with patch.object(EmailMultiAlternatives, "send") as again:
                self.assertFalse(deliver_outbound(other))
            again.assert_not_called()
            return 1

        with patch.object(EmailMultiAlternatives, "send", side_effect=second_worker) as sent:
            self.assertTrue(deliver_outbound(row))
        sent.assert_called_once()

    def test_a_row_claimed_elsewhere_is_not_counted_as_a_retry(self):
        self._reply()
        with patch("apps.inbox.email_service._claim", return_value=False):
            self.assertEqual(process_due(), {"sent": 0, "retried": 0, "dead": 0})

    def test_a_worker_that_dies_mid_send_leaves_the_row_for_later(self):
        row = self._reply()
        t0 = timezone.now()
        with (
            patch.object(EmailMultiAlternatives, "send", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            process_due(now=t0)
        row.refresh_from_db()
        self.assertEqual((row.status, row.attempts), ("queued", 1))
        self.assertEqual(process_due(now=t0)["sent"], 0)
        self.assertEqual(process_due(now=row.next_attempt_at)["sent"], 1)

    def test_an_inbox_with_sent_mail_can_be_deleted(self):
        row = self._reply()
        process_due()
        self.inbox.delete()
        row.refresh_from_db()
        self.assertIsNone(row.inbox_id)
        self.assertEqual(row.status, "sent")

    def test_mail_waiting_on_a_deleted_inbox_fails_at_once(self):
        row = self._reply()
        self.inbox.delete()
        self.assertEqual(process_due(), {"sent": 0, "retried": 0, "dead": 1})
        row.refresh_from_db()
        self.assertEqual(row.status, "dead")
        self.assertIn("inbox", row.last_error.lower())
        self.msg.refresh_from_db()
        self.assertEqual(self.msg.email_status, "failed")

    def test_a_ticket_deleted_while_sending_does_not_stop_the_batch(self):
        self._reply()

        def delete_ticket(*args, **kwargs):
            self.ticket.delete()
            return 1

        with patch.object(EmailMultiAlternatives, "send", side_effect=delete_ticket):
            self.assertEqual(process_due()["sent"], 1)

    def test_a_subject_with_a_line_break_still_goes_out(self):
        self.ticket.title = "Printer\r\n on fire"
        self.ticket.save(update_fields=["title"])
        self._reply()
        self.assertEqual(process_due()["sent"], 1)
        self.assertEqual(mail.outbox[0].subject, f"[#{self.ticket.id}] Printer on fire")

    def test_a_silent_mail_server_is_given_up_on(self):
        self.inbox.smtp_host = "smtp.acme.com"
        self.assertEqual(self.inbox.get_connection().timeout, 30)
