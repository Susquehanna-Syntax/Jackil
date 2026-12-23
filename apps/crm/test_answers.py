"""Sending a quote and the client's answer: who can give one, once, and what follows."""

import hashlib
import re
from datetime import timedelta
from threading import Barrier, Thread
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import connection
from django.test import Client, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.inbox.models import Inbox, OutboundEmail
from apps.notifications.models import Notification
from apps.projects.models import Project
from apps.tenancy.models import Organization, OrganizationMembership

from .answers import answer, project_key, send, token_hash
from .deals import start
from .models import CompanyProfile, ContactProfile, Deal, Quote, QuoteAnswer, Stage
from .quotes import duplicate, mark_sent, revise, save
from .test_quotes import QuoteCase, line

ACCEPT = {"decision": "accept", "name": "Cy Young", "agree": "on"}
DECLINE = {"decision": "decline", "name": "Cy Young", "reason": "Too dear"}


class AnswerCase(QuoteCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.addCleanup(cache.clear)
        self.person = self.contact()
        self.inbox = Inbox.get_default(self.org_a)
        self.visitor = Client(headers={"user-agent": "Browser " + "x" * 400})

    def sent(self, **data):
        """A quote that was emailed, and the path of its link."""
        quote = send(self.quote(**({"contact": self.person} | data)))
        body = OutboundEmail.objects.latest("pk").body
        return quote, re.search(r"/o/beta/q/[\w-]+/", body)[0]


class SendTests(AnswerCase):
    def test_the_contact_gets_the_pdf_and_a_link_nobody_can_look_up(self):
        quote, path = self.sent()
        row = OutboundEmail.objects.get()
        self.assertEqual(
            (row.to_addr, row.inbox, quote.status), (self.person.email, self.inbox, "sent")
        )
        self.assertEqual(row.attachments[0][0], f"{quote.number}.pdf")
        token = path.split("/")[-2]
        self.assertGreaterEqual(len(token), 43)
        self.assertEqual(quote.token_hash, token_hash(token))
        self.assertNotIn(token, str(Quote.objects.filter(pk=quote.pk).values()))
        call_command("process_outbox", verbosity=0)
        self.assertIn(token, mail.outbox[0].body)
        [(name, content, kind)] = mail.outbox[0].attachments
        self.assertEqual((kind, content), ("application/pdf", bytes(quote.pdf)))
        row.refresh_from_db()
        self.assertEqual((row.status, row.body, row.attachments), ("sent", "", []))

    def test_sending_again_ends_the_first_link(self):
        quote, first = self.sent()
        self.post("quote_send", quote.pk, data={})
        self.assertEqual(self.visitor.get(first).status_code, 404)
        body = OutboundEmail.objects.latest("pk").body
        self.assertEqual(self.visitor.get(re.search(r"/o/beta/q/\S+", body)[0]).status_code, 200)
        self.assertEqual(bytes(Quote.objects.get().pdf), bytes(quote.pdf))

    def test_a_quote_that_cannot_go_out_stays_a_draft(self):
        self.person.is_active = False
        self.person.save()
        gone = self.quote(contact=self.person)
        for quote in (self.quote(), gone):
            with self.assertRaisesMessage(ValidationError, "Choose a contact"):
                send(quote)
        self.person.is_active = True
        self.person.save()
        User.objects.filter(pk=self.person.pk).update(email=self.inbox.email_address)
        with self.assertRaisesMessage(ValidationError, "one of our own"):
            send(gone)
        Inbox.objects.all().delete()
        with self.assertRaisesMessage(ValidationError, "no inbox"):
            send(gone)
        gone.refresh_from_db()
        self.assertEqual((gone.status, gone.token_hash), ("draft", None))


class LinkTests(AnswerCase):
    def test_accepting_needs_no_account_and_happens_once(self):
        quote, path = self.sent()
        page = self.visitor.get(path)
        self.assertContains(page, "Accept the quote")
        self.assertEqual(page["Cache-Control"], "no-store, private")
        self.assertIn("noindex", page["X-Robots-Tag"])
        for wrong in ({"agree": ""}, {"name": " "}, {"decision": "x"}):
            self.assertContains(self.visitor.post(path, ACCEPT | wrong), "Accept the quote")
        self.assertFalse(QuoteAnswer.objects.exists())
        self.assertRedirects(self.visitor.post(path, ACCEPT), path)
        given = QuoteAnswer.objects.get()
        self.assertEqual((given.accepted, given.name, given.ip), (True, "Cy Young", "127.0.0.1"))
        self.assertEqual((len(given.user_agent), given.user, given.by_staff), (300, None, False))
        shown = self.visitor.get(f"{path}pdf/").content
        self.assertEqual(given.pdf_sha256, hashlib.sha256(shown).hexdigest())
        after = self.visitor.post(path, DECLINE)
        self.assertContains(after, "Accepted by Cy Young")
        self.assertNotContains(after, "Accept the quote")
        quote.refresh_from_db()
        self.assertEqual((quote.status, QuoteAnswer.objects.count()), ("accepted", 1))

    def test_declining_keeps_the_reason_and_leaves_the_deal(self):
        deal = Deal(organization=self.org_b, title="D", stage=Stage.objects.first())
        start(deal, self.agent)
        quote, path = self.sent(deal=deal)
        self.visitor.post(path, DECLINE)
        self.assertEqual(QuoteAnswer.objects.get().reason, "Too dear")
        deal.refresh_from_db()
        self.assertEqual(deal.stage.kind, "open")
        self.assertContains(self.get("quote_detail", quote.pk), "Too dear")

    def test_one_that_is_over_says_so_and_shows_nothing(self):
        late, late_path = self.sent()
        yesterday = timezone.localdate() - timedelta(days=1)
        Quote.objects.filter(pk=late.pk).update(valid_until=yesterday)
        old, old_path = self.sent()
        revise(mark(old), self.admin_a)
        for path, words in ((late_path, "has expired"), (old_path, "has been replaced")):
            with self.subTest(words=words):
                for page in (self.visitor.get(path), self.visitor.post(path, ACCEPT)):
                    self.assertContains(page, words)
                    self.assertNotContains(page, "New server")
                self.assertEqual(self.visitor.get(f"{path}pdf/").status_code, 404)
        self.assertFalse(QuoteAnswer.objects.exists())

    def test_other_addresses_and_other_ways_in(self):
        _, path = self.sent()
        for wrong in ("/q/x/", "/q/None/", "/q/%00/", f"{path[:-2]}/", "/q/x/pdf/"):
            self.assertEqual(self.visitor.get(wrong).status_code, 404, wrong)
        self.assertEqual(self.visitor.put(path).status_code, 405)
        self.assertEqual(Client(enforce_csrf_checks=True).post(path, ACCEPT).status_code, 403)
        with patch("apps.licensing.service.has_feature", return_value=False):
            self.assertEqual(self.visitor.get(path).status_code, 404)

    def test_there_is_a_limit_for_an_address_and_for_a_quote(self):
        _, path = self.sent()
        with patch("apps.ui.visitors.PER_MINUTE", 3):
            seen = [self.visitor.get("/q/x/").status_code for _ in range(4)]
            self.assertEqual(seen, [404, 404, 404, 429])
            # Behind a proxy nobody has an address; the quote is still counted.
            with patch("apps.ui.visitors.client_ip", return_value=None):
                seen = [self.visitor.get(path).status_code for _ in range(4)]
            self.assertEqual(seen, [200, 200, 200, 429])


def mark(quote):
    return Quote.objects.get(pk=quote.pk)


class AfterwardsTests(AnswerCase):
    def test_an_accepted_quote_wins_its_deal_and_starts_the_project(self):
        CompanyProfile.objects.create(organization=self.org_b, status="lead")
        deal = Deal(
            organization=self.org_b, title="D", stage=Stage.objects.first(), owner=self.agent
        )
        start(deal, self.agent)
        Project.objects.create(key="BET", name="Taken", organization=self.org_b)
        quote, path = self.sent(deal=deal, starts_project=True)
        self.visitor.post(path, ACCEPT)
        deal.refresh_from_db()
        self.org_b.crm.refresh_from_db()
        self.assertEqual((deal.stage.name, self.org_b.crm.status), ("Won", "client"))
        project = Quote.objects.get().project
        self.assertEqual((project.key, project.name), ("BET2", "New server"))
        self.assertEqual((project.organization, project.lead), (self.org_b, self.admin_a))
        self.assertTrue(project.columns.exists())
        told = Notification.objects.filter(verb__contains="accepted quote")
        self.assertEqual({note.recipient for note in told}, {self.admin_a, self.agent})
        mails = OutboundEmail.objects.filter(subject__contains="accepted")
        self.assertEqual({row.to_addr for row in mails}, {self.admin_a.email, self.agent.email})

    def test_who_left_the_team_is_not_told(self):
        OrganizationMembership.objects.filter(user=self.admin_a).delete()
        _, path = self.sent()
        self.visitor.post(path, ACCEPT)
        self.assertFalse(Notification.objects.filter(verb__contains="accepted").exists())

    def test_only_an_admin_has_a_quote_start_a_project(self):
        for person, expected in ((self.agent, False), (self.admin_a, True)):
            self.client.force_login(person)
            page = self.get("quote_create", "beta")
            self.assertEqual("starts_project" in page.context["form"].fields, expected)
            data = self.form({}, starts_project="on")
            self.post("quote_create", "beta", data=data)
            quote = Quote.objects.latest("pk")
            self.assertEqual(quote.starts_project, expected)
        self.assertFalse(duplicate(quote, self.agent).starts_project)
        self.assertTrue(duplicate(quote, self.admin_a).starts_project)

    def test_staff_write_down_what_they_were_told(self):
        quote = mark_sent(self.quote())
        data = {"decision": "accept", "name": "Cy", "reason": "On the phone"}
        self.assertContains(self.get("quote_answer", quote.pk), "Who told you")
        self.post("quote_answer", quote.pk, data=data)
        given = QuoteAnswer.objects.get()
        self.assertEqual(
            (given.by_staff, given.user, given.reason), (True, self.admin_a, "On the phone")
        )
        self.assertIsNone(given.ip)
        self.assertFalse(Notification.objects.filter(recipient=self.admin_a).exists())
        self.post("quote_answer", quote.pk, data=data | {"decision": "decline"})
        self.assertEqual(QuoteAnswer.objects.count(), 1)
        self.assertEqual(self.post("quote_answer", self.quote().pk, data=data).status_code, 302)
        self.assertEqual(QuoteAnswer.objects.count(), 1)

    def test_a_free_project_key(self):
        for prefix, key in (
            ("BETA", "BETA"),
            ("A-1", "A1"),
            ("1", "CO"),
            ("ABCDEFGHIJ", "ABCDEFG"),
        ):
            self.org_b.ticket_key_prefix = prefix
            self.assertEqual(project_key(self.org_b), key)


class PortalTests(AnswerCase):
    def setUp(self):
        super().setUp()
        self.colleague = self.contact(email="colleague@acme.example")
        self.client.force_login(self.person)

    def test_a_contact_sees_and_answers_their_own_quotes(self):
        quote, _ = self.sent()
        self.sent(title="To a colleague", contact=self.colleague)
        self.quote(title="A draft", contact=self.person)
        page = self.client.get(reverse("quotes:billing"))
        self.assertContains(page, "New server")
        for hidden in ("To a colleague", "A draft"):
            self.assertNotContains(page, hidden)
        mine = reverse("quotes:my_quote", args=[quote.pk])
        self.assertRedirects(self.client.post(mine, ACCEPT), mine)
        self.assertEqual(QuoteAnswer.objects.get().user, self.person)
        self.assertEqual(self.client.get(f"{mine}pdf/").content, bytes(quote.pdf))

    def test_the_billing_contact_sees_all_of_the_companys_and_no_others(self):
        theirs, _ = self.sent(title="To a colleague", contact=self.colleague)
        elsewhere = mark_sent(self.quote(title="Gamma", organization=self.gamma))
        url = reverse("quotes:my_quote", args=[theirs.pk])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertNotContains(self.client.get(reverse("notifications:list")), "/my/billing/")
        ContactProfile.objects.filter(user=self.person).update(billing_contact=True)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertContains(self.client.get(reverse("notifications:list")), "/my/billing/")
        for pk in (elsewhere.pk, self.quote().pk, 999):
            for name in ("quotes:my_quote", "quotes:my_quote_file"):
                self.assertEqual(self.client.get(reverse(name, args=[pk])).status_code, 404)

    def test_staff_have_their_own_pages_and_strangers_sign_in(self):
        quote, _ = self.sent()
        url = reverse("quotes:my_quote", args=[quote.pk])
        self.client.force_login(self.admin_b)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.visitor.get(url).status_code, 302)


class RaceTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_answers_at_once_leave_one(self):
        user = User.objects.create_user("racer", role="admin")
        quote = Quote(
            organization=Organization.default(), title="Race", valid_until=timezone.localdate()
        )
        quote = mark_sent(save(quote, [line()], user))
        together, results = Barrier(2), []

        def run(accepted):
            together.wait()
            try:
                answer(quote, accepted=accepted, name="Cy")
                results.append("answered")
            except ValidationError:
                results.append("refused")
            connection.close()

        threads = [Thread(target=run, args=(accepted,)) for accepted in (True, False)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), ["answered", "refused"])
        self.assertEqual(QuoteAnswer.objects.count(), 1)
