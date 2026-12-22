"""Activities, follow-ups, their reminders and the timeline of a company."""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

from apps.inbox.models import Inbox, OutboundEmail
from apps.notifications.models import Notification
from apps.tenancy.models import OrganizationMembership

from .models import Activity
from .reminders import send_reminders
from .tests import CrmCase
from .timeline import Timeline


def field(moment):
    return timezone.localtime(moment).strftime("%Y-%m-%dT%H:%M")


class ActivityCase(CrmCase):
    def setUp(self):
        super().setUp()
        self.now = timezone.now()

    def activity(self, subject="Quarterly call", hours=0, **data):
        data = {"organization": self.org_b, "kind": "call", "created_by": self.agent} | data
        return Activity.objects.create(
            subject=subject, done_at=self.now - timedelta(hours=hours), **data
        )

    def task(self, subject="Send the quote", due=0, **data):
        """One due in *due* minutes."""
        data = {"organization": self.org_b, "owner": self.admin_a} | data
        due_at = self.now + timedelta(minutes=due)
        return Activity.objects.create(kind="task", subject=subject, due_at=due_at, **data)


class LogTests(ActivityCase):
    def log(self, **data):
        base = {"kind": "call", "subject": "Hello", "done_at": field(self.now)}
        return self.post("activity_log", "beta", data=base | data)

    def test_a_call_is_logged_with_its_contact(self):
        person = self.contact()
        page = self.client.get(reverse("crm:activity_log", args=["beta"]), {"contact": person.pk})
        self.assertContains(page, f'value="{person.pk}" selected')
        self.assertEqual(self.log(contact=person.pk, body="Went well").status_code, 302)
        call = Activity.objects.get()
        self.assertEqual(
            (call.organization, call.contact, call.created_by), (self.org_b, person, self.admin_a)
        )
        for page in (self.get("company_detail", "beta"), self.get("contact_detail", person.pk)):
            self.assertContains(page, "Went well")

    def test_what_makes_no_sense_is_refused(self):
        elsewhere = self.ticket(self.gamma).created_by
        for wrong in (
            {"done_at": field(self.now + timedelta(days=1))},
            {"done_at": ""},
            {"kind": "task"},
            {"contact": elsewhere.pk},
            {"contact": self.agent.pk},
        ):
            with self.subTest(wrong=wrong):
                self.assertContains(self.log(**wrong), "field-error")
        page = self.get("activity_log", "beta", contact=elsewhere.pk)
        self.assertNotContains(page, elsewhere.username)
        self.assertFalse(Activity.objects.exists())

    def test_its_author_or_an_admin_deletes_it(self):
        call = self.activity(created_by=self.admin_a)
        self.client.force_login(self.agent)
        url = reverse("crm:activity_delete", args=[call.pk])
        self.assertNotContains(self.get("activity_edit", call.pk), url)
        self.assertEqual(self.client.post(url).status_code, 403)
        self.client.force_login(self.admin_b)
        self.assertContains(self.get("activity_edit", call.pk), url)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertFalse(Activity.objects.exists())


class FollowUpTests(ActivityCase):
    def add(self, **data):
        base = {"subject": "Send it", "due_at": field(self.now), "owner": self.admin_a.pk}
        return self.post("follow_up_create", "beta", data=base | data)

    def test_one_given_to_somebody_else_tells_them(self):
        self.add()
        self.assertFalse(Notification.objects.exists())
        self.add(owner=self.agent.pk, subject="x" * 200)
        note = Notification.objects.get()
        self.assertEqual((note.recipient, note.organization), (self.agent, self.org_b))
        self.client.force_login(self.agent)
        opened = self.client.get(reverse("notifications:open", args=[note.pk]))
        self.assertRedirects(opened, "/crm/company/beta/")
        OrganizationMembership.objects.filter(user=self.agent).delete()
        self.assertNotContains(self.client.get(reverse("notifications:list")), "follow-up")

    def test_only_the_companys_staff_can_have_one(self):
        for person in (self.person("sam", "agent", self.gamma), self.ticket(self.org_b).created_by):
            self.assertContains(self.add(owner=person.pk), "field-error")
        self.assertContains(self.add(due_at=""), "field-error")

    def test_my_list_has_my_open_ones_soonest_first(self):
        later, late = self.task("Later", due=600), self.task("Late", due=-600)
        self.task("Somebody else", owner=self.agent)
        self.task("Done", done_at=self.now)
        self.task("Not my company", organization=self.gamma)
        page = self.get("follow_ups")
        self.assertEqual(list(page.context["page"]), [late, later])
        self.assertContains(page, "Overdue", count=1)

    def test_done_and_opened_again(self):
        task = self.task()
        done = self.post("follow_up_done", task.pk, data={"list": "1"})
        self.assertRedirects(done, reverse("crm:follow_ups"))
        self.assertContains(self.get("company_detail", "beta"), "Nothing planned")
        self.assertEqual([e["row"] for e in Timeline(self.org_b)[:5]], [task])
        self.post("follow_up_done", task.pk, data={"reopen": ""})
        self.assertNotContains(self.get("company_detail", "beta"), "Nothing planned")
        self.assertEqual(Timeline(self.org_b).count(), 0)
        self.assertEqual(self.post("follow_up_done", self.activity().pk, data={}).status_code, 404)


class ReminderTests(ActivityCase):
    def setUp(self):
        super().setUp()
        Inbox.objects.create(
            name="Help", email_address="help@a.example", organization=self.org_a, active=True
        )

    def test_what_is_due_is_told_once(self):
        for due in (10, -5000):
            self.task(due=due)
        self.task(due=60)
        self.task(done_at=self.now)
        self.assertEqual((send_reminders(), send_reminders()), (2, 0))
        self.assertEqual(Notification.objects.filter(recipient=self.admin_a).count(), 2)
        mail = OutboundEmail.objects.first()
        self.assertEqual(mail.to_addr, self.admin_a.email)
        self.assertEqual(mail.subject, "Follow-up due: Send the quote (Beta)")
        self.assertIn("/crm/company/beta/", mail.body)

    def test_a_new_date_or_owner_reminds_again_and_nothing_else_does(self):
        self.now = self.now.replace(second=0, microsecond=0)  # all the form can hold
        task = self.task()
        send_reminders()
        same = {"subject": "Changed", "due_at": field(task.due_at), "owner": self.admin_a.pk}
        self.post("activity_edit", task.pk, data=same)
        self.assertEqual(send_reminders(), 0)
        self.post("activity_edit", task.pk, data=same | {"owner": self.agent.pk})
        self.assertEqual(send_reminders(), 1)
        sooner = field(self.now - timedelta(hours=3))
        self.post("activity_edit", task.pk, data=same | {"due_at": sooner})
        self.assertEqual(send_reminders(), 1)

    def test_email_can_be_turned_off(self):
        self.admin_a.preferences = {"email": {"follow_up": False}}
        self.admin_a.save()
        self.task()
        self.assertEqual(send_reminders(), 1)
        self.assertFalse(OutboundEmail.objects.exists())

    def test_who_left_and_who_has_no_business_edition_hear_nothing(self):
        self.task(owner=self.agent)
        OrganizationMembership.objects.filter(user=self.agent).delete()
        self.task(organization=self.gamma)
        self.assertEqual(send_reminders(), 0)
        self.task()
        profile = reverse("accounts:profile")
        self.assertContains(self.client.get(profile), "email_follow_up")
        with patch("apps.licensing.service.has_feature", return_value=False):
            self.assertNotContains(self.client.get(profile), "email_follow_up")
            self.assertEqual(send_reminders(), 0)

    def test_one_that_fails_does_not_hold_up_the_rest(self):
        self.task("Bad", due=-10)
        self.task("Good")

        def mail(inbox, to, subject, body):
            if "Bad" in subject:
                raise RuntimeError("no")

        out = StringIO()
        with (
            patch("apps.crm.reminders.queue_mail", mail),
            self.assertLogs("jackil.crm", "ERROR"),
        ):
            call_command("crm_reminders", stdout=out)
        self.assertIn("Sent 1 ", out.getvalue())
        # Nothing of the one that failed stays, so it is tried again.
        self.assertEqual(Notification.objects.count(), 1)
        self.assertEqual(send_reminders(), 1)


class TimelineTests(ActivityCase):
    def test_everything_in_the_order_it_happened(self):
        ticket = self.ticket(self.org_b)
        at = {n: self.now - timedelta(hours=n) for n in (1, 3)}
        type(ticket).objects.filter(pk=ticket.pk).update(created_at=at[3], closed_at=at[1])
        self.ticket(self.gamma)
        self.activity("First", hours=4)
        self.activity("Between", hours=2)
        self.task()
        entries = Timeline(self.org_b)[:50]
        seen = [(e["kind"], getattr(e["row"], "subject", "")) for e in entries]
        self.assertEqual(
            seen,
            [("resolved", ""), ("activity", "Between"), ("opened", ""), ("activity", "First")],
        )

    def test_fifty_a_page_and_none_lost_between_pages(self):
        Activity.objects.bulk_create(
            Activity(
                organization=self.org_b, kind="note", subject=str(n), done_at=self.now, owner=None
            )
            for n in range(120)
        )
        self.assertContains(self.get("company_detail", "beta"), "The whole timeline")
        seen = []
        for number, size in ((1, 50), (2, 50), (3, 20)):
            page = self.get("company_timeline", "beta", page=number).context["page"]
            self.assertEqual(len(page.object_list), size)
            seen += [entry["row"].subject for entry in page.object_list]
        self.assertEqual(len(set(seen)), 120)
