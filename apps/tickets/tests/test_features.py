import re
from unittest import mock

from django.db import transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.models import User
from apps.api.serializers import TicketSerializer
from apps.customfields.models import RequestForm
from apps.notifications.models import Notification
from apps.tenancy.models import Organization
from apps.tickets.models import Ticket, TicketRating
from apps.tickets.services import post_message
from config.features import enabled_features, feature_enabled


class FeatureRegistryTests(SimpleTestCase):
    def test_enabled_features_includes_installed(self):
        features = enabled_features()
        self.assertIn("sla", features)
        self.assertIn("automation", features)
        self.assertIn("customfields", features)
        self.assertIn("api", features)
        self.assertIn("reports", features)

    def test_feature_enabled_true_for_installed(self):
        self.assertIs(feature_enabled("automation"), True)

    def test_feature_enabled_false_for_unknown(self):
        self.assertIs(feature_enabled("nonexistent_feature"), False)


class PageScriptTests(TestCase):
    """The pages' inline scripts moved to static files (issue #28)."""

    def setUp(self):
        self.customer = User.objects.create_user(username="cust", password="pass", role="customer")
        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.customer)

    def test_detail_page_loads_its_script_file(self):
        self.client.force_login(self.agent)
        resp = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertContains(resp, "js/tickets-detail.js")

    def test_customer_list_loads_its_script_file(self):
        self.client.force_login(self.customer)
        resp = self.client.get(reverse("tickets:customer_tickets"))
        self.assertContains(resp, "js/tickets-customer.js")

    def test_create_page_loads_its_script_file(self):
        self.client.force_login(self.customer)
        resp = self.client.get(reverse("tickets:ticket_create"))
        self.assertContains(resp, "js/tickets-create.js")


class MacroButtonStyleTests(TestCase):
    """Issue #31: the Macros button must not look disabled next to Attach files."""

    def setUp(self):
        from apps.accounts.models import User
        from apps.tickets.models import Ticket

        self.agent = User.objects.create_user(username="agent", password="pass", role="agent")
        self.ticket = Ticket.objects.create(title="T", description="D", created_by=self.agent)

    def test_detail_page_macro_btn_matches_attach_files(self):
        self.client.force_login(self.agent)
        r = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk]))
        self.assertEqual(r.status_code, 200)
        tags = re.findall(r"<button[^>]*id=\"macro_btn\"[^>]*>", r.content.decode())
        self.assertEqual(len(tags), 1)
        # The same class as the Attach files label, and nothing that adds a
        # border or hover jump it does not have.
        self.assertIn('class="composer-attach"', tags[0])
        self.assertNotIn("btn", tags[0].replace("macro_btn", ""))

    def test_button_reset_rule_exists(self):
        from django.conf import settings

        css = (settings.BASE_DIR / "static/css/style.css").read_text()
        self.assertRegex(
            css, r"button\.composer-attach\s*\{[^}]*background:\s*none[^}]*border:\s*none"
        )


class LogOnBehalfTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user(
            username="logger",
            email="logger@example.com",
            password="pass",
            role="agent",
            first_name="Agent",
        )
        self.customer = User.objects.create_user(
            username="requester",
            email="requester@example.com",
            password="pass",
            role="customer",
        )
        self.other_customer = User.objects.create_user(
            username="other",
            email="other@example.com",
            password="pass",
            role="customer",
        )

    def create_ticket(self, **overrides):
        data = {"title": "Logged ticket", "description": "Details"}
        data.update(overrides)
        return self.client.post(reverse("tickets:ticket_create"), data)

    def test_agent_logs_ticket_for_customer(self):
        self.client.force_login(self.agent)
        response = self.create_ticket(requester=self.customer.pk, source="phone")

        self.assertEqual(response.status_code, 302)
        ticket = Ticket.objects.get(title="Logged ticket")
        self.assertEqual(ticket.created_by, self.customer)
        self.assertEqual(ticket.logged_by, self.agent)
        self.assertEqual(ticket.source, "phone")

    def test_customer_cannot_set_requester(self):
        self.client.force_login(self.customer)
        response = self.create_ticket(requester=self.other_customer.pk, source="phone")

        self.assertEqual(response.status_code, 302)
        ticket = Ticket.objects.get(title="Logged ticket")
        self.assertEqual(ticket.created_by, self.customer)
        self.assertIsNone(ticket.logged_by)
        self.assertEqual(ticket.source, "web")

    def test_new_contact_created_as_customer(self):
        self.client.force_login(self.agent)
        response = self.create_ticket(
            new_contact_name="New Contact", new_contact_email="new@example.com"
        )

        self.assertEqual(response.status_code, 302)
        ticket = Ticket.objects.get(title="Logged ticket")
        self.assertEqual(ticket.created_by.role, "customer")
        self.assertEqual(ticket.created_by.email, "new@example.com")
        self.assertEqual(ticket.created_by.get_full_name(), "New Contact")
        self.assertEqual(ticket.logged_by, self.agent)

    def test_new_contact_reuses_existing_customer_email(self):
        self.client.force_login(self.agent)
        response = self.create_ticket(
            new_contact_name="Different Name", new_contact_email=self.customer.email.upper()
        )

        self.assertEqual(response.status_code, 302)
        ticket = Ticket.objects.get(title="Logged ticket")
        self.assertEqual(ticket.created_by, self.customer)
        self.assertEqual(User.objects.filter(email__iexact=self.customer.email).count(), 1)

    def test_new_contact_refused_when_email_is_an_agent(self):
        self.client.force_login(self.agent)
        response = self.create_ticket(
            new_contact_name="Not a customer", new_contact_email=self.agent.email
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(Ticket.objects.filter(title="Logged ticket").exists())

    def test_phone_source_accepted_for_agent_only(self):
        self.client.force_login(self.agent)
        response = self.create_ticket(title="Agent phone", source="phone")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Ticket.objects.get(title="Agent phone").source, "phone")

        self.client.force_login(self.customer)
        response = self.create_ticket(title="Customer phone", source="phone")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(Ticket.objects.get(title="Customer phone").source, "web")

    def test_requester_change_records_system_event(self):
        ticket = Ticket.objects.create(
            title="Existing", description="Details", created_by=self.customer
        )
        self.client.force_login(self.agent)
        response = self.client.post(
            reverse("tickets:ticket_edit", args=[ticket.pk]),
            {
                "title": ticket.title,
                "description": ticket.description,
                "requester": self.other_customer.pk,
                "status": ticket.status,
                "priority": ticket.priority,
            },
        )

        self.assertEqual(response.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.created_by, self.other_customer)
        event = ticket.messages.filter(kind="system").latest("created_at")
        self.assertEqual(event.body, "Requester changed from requester to other")

    def edit(self, ticket, **fields):
        return self.client.post(
            reverse("tickets:ticket_edit", args=[ticket.pk]),
            {
                "title": "Existing",
                "description": "Details",
                "status": ticket.status,
                "priority": ticket.priority,
                **fields,
            },
        )

    def test_replies_go_to_the_new_requester_not_the_address_it_came_from(self):
        from apps.inbox.email_service import recipient_for

        ticket = Ticket.objects.create(
            title="Mailed",
            description="d",
            created_by=self.customer,
            requester_email="requester@home.example",
        )
        self.client.force_login(self.agent)
        self.edit(ticket, requester=self.customer.pk)
        ticket.refresh_from_db()
        self.assertEqual(ticket.requester_email, "requester@home.example")
        self.edit(ticket, requester=self.other_customer.pk)
        ticket.refresh_from_db()
        self.assertEqual(recipient_for(ticket), "other@example.com")

    def test_a_requester_who_left_does_not_block_the_edit(self):
        ticket = Ticket.objects.create(title="Old", description="d", created_by=self.customer)
        User.objects.filter(pk=self.customer.pk).update(is_active=False)
        self.client.force_login(self.agent)
        self.assertEqual(self.edit(ticket, requester=self.customer.pk).status_code, 302)
        self.assertEqual(self.edit(ticket, requester="").status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.created_by, self.customer)
        self.assertFalse(ticket.messages.filter(body__startswith="Requester changed").exists())

    def test_people_outside_the_organization_are_not_offered_or_accepted(self):
        from apps.tenancy.models import Organization

        elsewhere = User.objects.create_user(
            username="stranger",
            email="stranger@example.com",
            password="pass",
            role="customer",
            organization=Organization.objects.create(name="Elsewhere", slug="elsewhere"),
        )
        self.client.force_login(self.agent)
        for fields in (
            {"requester": elsewhere.pk},
            {"requester": "x"},
            {"new_contact_email": elsewhere.email},
        ):
            with self.subTest(fields=fields):
                self.assertEqual(self.create_ticket(**fields).status_code, 400)
        search = reverse("tickets:user_search")
        found = self.client.get(search, {"requester": 1, "q": "example.com"}).json()["users"]
        self.assertEqual({u["username"] for u in found}, {"logger", "requester", "other"})
        staff = self.client.get(search, {"q": "example.com"}).json()["users"]
        self.assertEqual({u["username"] for u in staff}, {"logger"})
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(search, {"requester": 1}).status_code, 403)

    def test_a_refused_form_keeps_the_chosen_requester(self):
        self.client.force_login(self.agent)
        response = self.create_ticket(title="", requester=self.customer.pk)
        self.assertContains(response, f'value="{self.customer.pk}" selected')

    def test_customer_my_tickets_shows_logged_ticket(self):
        self.client.force_login(self.agent)
        self.create_ticket(title="For the customer", requester=self.customer.pk)

        self.client.force_login(self.customer)
        response = self.client.get(reverse("tickets:customer_tickets"))
        self.assertContains(response, "For the customer")

    def test_customer_can_rate_logged_ticket_after_resolution(self):
        self.client.force_login(self.agent)
        self.create_ticket(title="Rated ticket", requester=self.customer.pk)
        ticket = Ticket.objects.get(title="Rated ticket")
        Ticket.objects.filter(pk=ticket.pk).update(status="resolved")

        self.client.force_login(self.customer)
        with mock.patch("apps.licensing.service.has_feature", return_value=True):
            response = self.client.post(
                reverse("tickets:ticket_rate", args=[ticket.pk]), {"score": 5}
            )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(TicketRating.objects.filter(ticket=ticket, score=5).exists())


class WatcherTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            username="watch-customer", password="pass", role="customer"
        )
        self.agent = User.objects.create_user(username="watch-agent", password="pass", role="agent")
        self.watcher = User.objects.create_user(username="watcher", password="pass", role="agent")
        self.ticket = Ticket.objects.create(
            title="Watch me", description="D", created_by=self.customer
        )
        self.detail_url = reverse("tickets:ticket_detail", args=[self.ticket.pk])
        self.watch_url = reverse("tickets:ticket_watch", args=[self.ticket.pk])

    def test_watch_toggles(self):
        self.client.force_login(self.agent)
        response = self.client.get(self.detail_url)
        self.assertContains(response, "Watch")
        self.assertContains(response, "0 watchers")

        response = self.client.post(self.watch_url)
        self.assertRedirects(response, self.detail_url)
        self.assertTrue(self.ticket.watchers.filter(pk=self.agent.pk).exists())
        response = self.client.get(self.detail_url)
        self.assertContains(response, "Unwatch")
        self.assertContains(response, "1 watcher")

        response = self.client.post(self.watch_url)
        self.assertRedirects(response, self.detail_url)
        self.assertFalse(self.ticket.watchers.filter(pk=self.agent.pk).exists())

    def test_watcher_notified_on_reply(self):
        self.ticket.watchers.add(self.watcher)
        post_message(self.ticket, self.agent, "A reply")
        self.assertTrue(
            Notification.objects.filter(ticket=self.ticket, recipient=self.watcher).exists()
        )

    def test_a_watcher_who_left_hears_nothing_more(self):
        self.ticket.watchers.add(self.watcher)
        elsewhere = Organization.objects.create(name="B", slug="b", ticket_key_prefix="BBB")
        for change in ({"organization": elsewhere}, {"role": "customer"}, {"is_active": False}):
            with self.subTest(change=change), transaction.atomic():
                User.objects.filter(pk=self.watcher.pk).update(**change)
                post_message(self.ticket, self.agent, "A reply")
                self.assertFalse(Notification.objects.filter(recipient=self.watcher).exists())
                transaction.set_rollback(True)

    def test_actor_not_notified_as_watcher(self):
        self.ticket.watchers.add(self.agent)
        post_message(self.ticket, self.agent, "A reply")
        self.assertFalse(
            Notification.objects.filter(ticket=self.ticket, recipient=self.agent).exists()
        )

    def test_customer_cannot_watch(self):
        self.client.force_login(self.customer)
        response = self.client.post(self.watch_url)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.ticket.watchers.count(), 0)


class TicketTypeTests(TestCase):
    def setUp(self):
        self.agent = User.objects.create_user(
            username="type-agent", email="type-agent@example.com", password="pass", role="agent"
        )
        self.customer = User.objects.create_user(
            username="type-customer",
            email="type-customer@example.com",
            password="pass",
            role="customer",
        )

    def test_default_type_is_incident(self):
        ticket = Ticket.objects.create(
            title="Default type", description="Details", created_by=self.customer
        )

        self.assertEqual(ticket.ticket_type, "incident")

    def test_form_sets_type_on_create(self):
        form = RequestForm.objects.create(name="Change request", ticket_type="change")
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse("tickets:ticket_create"),
            {
                "title": "From form",
                "description": "Details",
                "form_slug": form.slug,
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Ticket.objects.get(title="From form").ticket_type, "change")

    def test_customer_cannot_set_type(self):
        self.client.force_login(self.customer)

        response = self.client.post(
            reverse("tickets:ticket_create"),
            {
                "title": "Customer type",
                "description": "Details",
                "ticket_type": "change",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(Ticket.objects.get(title="Customer type").ticket_type, "incident")

    def test_agent_can_set_type_on_create_and_edit(self):
        self.client.force_login(self.agent)
        response = self.client.post(
            reverse("tickets:ticket_create"),
            {
                "title": "Agent type",
                "description": "Details",
                "ticket_type": "request",
            },
        )
        self.assertEqual(response.status_code, 302)
        ticket = Ticket.objects.get(title="Agent type")
        self.assertEqual(ticket.ticket_type, "request")

        response = self.client.post(
            reverse("tickets:ticket_edit", args=[ticket.pk]),
            {
                "title": ticket.title,
                "description": ticket.description,
                "status": ticket.status,
                "priority": ticket.priority,
                "ticket_type": "change",
            },
        )

        self.assertEqual(response.status_code, 302)
        ticket.refresh_from_db()
        self.assertEqual(ticket.ticket_type, "change")

    def test_type_filter(self):
        incident = Ticket.objects.create(
            title="Incident ticket", description="Details", ticket_type="incident"
        )
        change = Ticket.objects.create(
            title="Change ticket", description="Details", ticket_type="change"
        )
        self.client.force_login(self.agent)

        response = self.client.get(reverse("tickets:ticket_list"), {"type": "change"})

        self.assertContains(response, change.title)
        self.assertNotContains(response, incident.title)
        self.assertContains(response, 'name="type"')

    def test_a_change_of_type_is_in_the_history_and_on_the_page(self):
        ticket = Ticket.objects.create(title="T", description="D", created_by=self.customer)
        self.client.force_login(self.agent)
        url = reverse("api:ticket-detail", args=[ticket.pk])
        self.client.patch(url, {"ticket_type": "change"}, content_type="application/json")
        event = ticket.events.get(kind="type")
        self.assertEqual((event.old_value, event.new_value), ("incident", "change"))
        self.assertEqual(event.actor, self.agent)
        self.client.patch(url, {"title": "Same type"}, content_type="application/json")
        self.assertEqual(ticket.events.filter(kind="type").count(), 1)
        page = self.client.get(reverse("tickets:ticket_detail", args=[ticket.pk]))
        self.assertContains(page, '<span class="tag">Change</span>')
        found = self.client.get(reverse("api:ticket-list"), {"type": "incident"}).json()
        self.assertEqual(found.get("results", found), [])

    def test_api_reads_and_writes_type(self):
        ticket = Ticket.objects.create(title="API type", description="Details")

        self.assertEqual(TicketSerializer(ticket).data["ticket_type"], "incident")
        serializer = TicketSerializer(ticket, data={"ticket_type": "change"}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        ticket.refresh_from_db()
        self.assertEqual(ticket.ticket_type, "change")
