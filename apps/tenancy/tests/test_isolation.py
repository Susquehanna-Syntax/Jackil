"""No URL shows one organization's rows to another's staff (issue #16).

Every URL name is in exactly one of the three tables below, so a new one fails
``test_every_url_is_classified`` until somebody says how it keeps organizations
apart. ``ROWS`` name a row: a 404 for the other organization. ``LISTS`` show
rows: none of the other organization's. ``SHARED`` show no tenant rows at all.
"""

import uuid

from django.db import transaction
from django.urls import get_resolver, reverse
from django.urls.resolvers import URLResolver
from django.utils import timezone

from apps.accounts.models import Department, User
from apps.api.models import ApiKey, Webhook
from apps.automation.models import AssignmentGroup, AutomationRule, Macro
from apps.crm.models import (
    AccountingConnection,
    Activity,
    ClientReport,
    Contract,
    Deal,
    Invoice,
    Payment,
    Quote,
    Stage,
)
from apps.customfields.models import CustomField, RequestForm
from apps.links.service import add_link
from apps.notifications.models import Notification
from apps.portals.models import Portal
from apps.reports.models import ReportSchedule
from apps.sla.models import BusinessSchedule, SLAPolicy
from apps.tickets.models import Attachment, TicketMessage
from apps.timetracking.models import TimeEntry

from .test_api_scoping import OneOfEach

#: URL name -> the arguments that name organization B's row.
ROWS = {
    "tickets:saved_view_delete": lambda t: [t.view.pk],
    "tickets:ticket_detail": lambda t: [t.theirs.pk],
    "tickets:ticket_edit": lambda t: [t.theirs.pk],
    "tickets:ticket_assign": lambda t: [t.theirs.pk],
    "tickets:ticket_rate": lambda t: [t.theirs.pk],
    "tickets:ticket_watch": lambda t: [t.theirs.pk],
    "tickets:ticket_split": lambda t: [t.theirs.pk],
    "tickets:ticket_parent": lambda t: [t.theirs.pk],
    "tickets:ticket_presence": lambda t: [t.theirs.pk],
    "tickets:attachment_download": lambda t: [t.attachment.pk],
    "console:inbox_edit": lambda t: [t.inbox_b.pk],
    "console:inbox_delete": lambda t: [t.inbox_b.pk],
    "inbox:oauth_connect": lambda t: [t.inbox_b.pk],
    "inbox:oauth_disconnect": lambda t: [t.inbox_b.pk],
    "console:portal_edit": lambda t: [t.portal.pk],
    "console:portal_arrange": lambda t: [t.portal.pk],
    "console:portal_delete": lambda t: [t.portal.pk],
    "console:portal_publish": lambda t: [t.portal.pk],
    "console:portal_make_default": lambda t: [t.portal.pk],
    "console:sla_policy_edit": lambda t: [t.policy.pk],
    "console:sla_policy_delete": lambda t: [t.policy.pk],
    "console:sla_policy_targets": lambda t: [t.policy.pk],
    "console:sla_schedule_edit": lambda t: [t.sla_schedule.pk],
    "console:sla_schedule_delete": lambda t: [t.sla_schedule.pk],
    "console:macro_edit": lambda t: [t.macro.pk],
    "console:macro_delete": lambda t: [t.macro.pk],
    "tickets:macro_render": lambda t: [],
    "crm:company_detail": lambda t: [t.org_b.slug],
    "crm:company_edit": lambda t: [t.org_b.slug],
    "crm:company_topic": lambda t: [t.org_b.slug, "history"],
    "crm:activity_log": lambda t: [t.org_b.slug],
    "crm:follow_up_create": lambda t: [t.org_b.slug],
    "crm:company_deal_create": lambda t: [t.org_b.slug],
    "crm:deal_detail": lambda t: [t.deal.pk],
    "crm:deal_edit": lambda t: [t.deal.pk],
    "crm:deal_move": lambda t: [t.deal.pk],
    "crm:deal_delete": lambda t: [t.deal.pk],
    "crm:invoice_create": lambda t: [t.org_b.slug],
    "crm:invoice_detail": lambda t: [t.invoice.pk],
    "crm:invoice_edit": lambda t: [t.invoice.pk],
    "crm:invoice_file": lambda t: [t.invoice.pk],
    "crm:invoice_send": lambda t: [t.invoice.pk],
    "crm:invoice_issue": lambda t: [t.invoice.pk],
    "crm:invoice_delete": lambda t: [t.invoice.pk],
    "crm:invoice_void": lambda t: [t.invoice.pk],
    "crm:accounting_settle": lambda t: [t.synced.pk],
    "crm:invoice_credit": lambda t: [t.invoice.pk],
    "crm:invoice_copy": lambda t: [t.invoice.pk],
    "crm:payment_create": lambda t: [t.invoice.pk],
    "crm:payment_delete": lambda t: [t.payment.pk],
    "crm:contract_create": lambda t: [t.org_b.slug],
    "crm:contract_detail": lambda t: [t.contract.pk],
    "client_reports:detail": lambda t: [t.client_report.pk],
    "client_reports:edit": lambda t: [t.client_report.pk],
    "client_reports:send": lambda t: [t.client_report.pk],
    "client_reports:delete": lambda t: [t.client_report.pk],
    "client_reports:page": lambda t: [t.client_report.pk, 2026, 1],
    "crm:contract_edit": lambda t: [t.contract.pk],
    "crm:contract_activate": lambda t: [t.contract.pk],
    "crm:contract_cancel": lambda t: [t.contract.pk],
    "crm:quote_create": lambda t: [t.org_b.slug],
    "crm:quote_detail": lambda t: [t.quote.pk],
    "crm:quote_edit": lambda t: [t.quote.pk],
    "crm:quote_file": lambda t: [t.quote.pk],
    "crm:quote_send": lambda t: [t.quote.pk],
    "crm:quote_answer": lambda t: [t.quote.pk],
    "crm:quote_sent": lambda t: [t.quote.pk],
    "crm:quote_revise": lambda t: [t.quote.pk],
    "crm:quote_duplicate": lambda t: [t.quote.pk],
    "crm:activity_edit": lambda t: [t.activity.pk],
    "crm:activity_delete": lambda t: [t.activity.pk],
    "crm:follow_up_done": lambda t: [t.activity.pk],
    "crm:contact_create": lambda t: [t.org_b.slug],
    "crm:contact_detail": lambda t: [t.theirs.created_by_id],
    "crm:contact_edit": lambda t: [t.theirs.created_by_id],
    "console:approver_set": lambda t: [t.theirs.created_by_id],
    "console:rule_edit": lambda t: [t.rule.pk],
    "console:rule_delete": lambda t: [t.rule.pk],
    "console:group_edit": lambda t: [t.group.pk],
    "console:key_delete": lambda t: [t.key.pk],
    "console:webhook_edit": lambda t: [t.webhook.pk],
    "console:webhook_rotate_secret": lambda t: [t.webhook.pk],
    "console:webhook_delete": lambda t: [t.webhook.pk],
    "console:field_edit": lambda t: [t.field.pk],
    "console:field_delete": lambda t: [t.field.pk],
    "console:reqform_edit": lambda t: [t.form.pk],
    "console:reqform_delete": lambda t: [t.form.pk],
    "help:article": lambda t: [t.page.slug],
    "help:legacy": lambda t: [t.page.slug],
    "portals:portal": lambda t: [t.portal.slug],
    "portals:portal_search": lambda t: [t.portal.slug],
    "portals:portal_article": lambda t: [t.portal.slug, t.page.slug],
    "portals:portal_suggest": lambda t: [t.portal.slug],
    "portals:portal_pins": lambda t: [t.portal.slug],
    "notifications:open": lambda t: [t.note.pk],
    "dashboards:dashboard-detail": lambda t: [t.board.pk],
    "dashboards:dashboard-layout": lambda t: [t.board.pk],
    "dashboards:dashboard-share": lambda t: [t.board.pk],
    "items:kind_delete": lambda t: [t.kind.pk],
    "items:item_detail": lambda t: [t.item.pk],
    "items:item_edit": lambda t: [t.item.pk],
    "items:item_delete": lambda t: [t.item.pk],
    "items:item_link_host": lambda t: [t.item.pk],
    "wiki:space_detail": lambda t: [t.space.slug],
    "wiki:space_edit": lambda t: [t.space.slug],
    "wiki:page_detail": lambda t: [t.page.slug],
    "wiki:page_edit": lambda t: [t.page.slug],
    "wiki:page_history": lambda t: [t.page.slug],
    "wiki:page_version": lambda t: [t.page.slug, 1],
    "wiki:page_diff": lambda t: [t.page.slug],
    "wiki:page_restore": lambda t: [t.page.slug, 1],
    "wiki:page_move": lambda t: [t.page.slug],
    "wiki:page_delete": lambda t: [t.page.slug],
    "wiki:page_attach": lambda t: [t.page.slug],
    "wiki:attachment_download": lambda t: [t.file.pk],
    "projects:issue_detail": lambda t: [t.ref],
    "projects:issue_edit": lambda t: [t.ref],
    "projects:issue_move": lambda t: [t.ref],
    "projects:issue_comment": lambda t: [t.ref],
    "projects:project_detail": lambda t: [t.project.key],
    "projects:project_settings": lambda t: [t.project.key],
    "projects:issue_create": lambda t: [t.project.key],
    "projects:escalate": lambda t: [t.theirs.pk],
    "projects:backlog": lambda t: [t.project.key],
    "projects:board": lambda t: [t.project.key],
    "projects:board_data": lambda t: [t.project.key],
    "projects:board_move": lambda t: [t.project.key],
    "projects:reports": lambda t: [t.project.key],
    "projects:reports_data": lambda t: [t.project.key, "velocity"],
    "projects:reports_cost_csv": lambda t: [t.project.key],
    "projects:backlog_data": lambda t: [t.project.key],
    "projects:backlog_rank": lambda t: [t.project.key],
    "projects:sprint_create": lambda t: [t.project.key],
    "projects:sprint_start": lambda t: [t.project.key, t.sprint.pk],
    "projects:sprint_complete": lambda t: [t.project.key, t.sprint.pk],
    "projects:sprint_edit": lambda t: [t.project.key, t.sprint.pk],
    "api:ticket-detail": lambda t: [t.theirs.pk],
    "api:ticket-messages": lambda t: [t.theirs.pk],
    "api:ticket-attachments": lambda t: [t.theirs.pk],
    "api:attachment-detail": lambda t: [t.attachment.pk],
    "api:department-detail": lambda t: [t.department.pk],
    "api:user-detail": lambda t: [t.admin_b.pk],
    "api:article-detail": lambda t: [t.page.pk],
    "api:item-detail": lambda t: [t.item.pk],
    "api:project-detail": lambda t: [t.project.pk],
    "api:issue-detail": lambda t: [t.project.issues.first().pk],
    "api:time-detail": lambda t: [t.entry.pk],
    "reports:api_detail": lambda t: [t.report.pk],
    "reports:report_data": lambda t: [t.report.pk, 0],
    "reports:report_data_csv": lambda t: [t.report.pk, 0],
    "reports:report_edit": lambda t: [t.report.pk],
    "reports:report_schedule": lambda t: [t.report.pk],
    "reports:report_schedule_delete": lambda t: [t.report.pk, t.schedule.pk],
    "reports:report_page": lambda t: [t.report.pk],
    "timetracking:ticket-time-add": lambda t: [t.theirs.pk],
    "timetracking:ticket-time-delete": lambda t: [t.entry.pk],
    "timetracking:timer-start": lambda t: [t.theirs.pk],
    "timetracking:timer-stop": lambda t: [t.entry.pk],
}


#: Row URLs whose identifying rows are query parameters rather than path args.
ROW_QUERIES = {
    "tickets:macro_render": lambda t: f"?macro={t.macro.pk}&ticket={t.theirs.pk}",
}


def _none(t):
    return []


#: URL name -> (arguments, query). None of B's names may be in the answer.
LISTS = {
    "tickets:dashboard": (_none, ""),
    "tickets:customer_tickets": (_none, ""),
    "tickets:ticket_list": (_none, ""),
    "tickets:ticket_create": (_none, ""),
    "tickets:user_search": (_none, "?q=b"),
    "tickets:ticket_merge": (_none, "?ids={ticket}"),
    "tickets:ticket_export": (_none, ""),
    "tickets:activity_log": (_none, ""),
    "tickets:audit_log": (_none, ""),
    "tickets:global_search": (_none, "?q=beta"),
    "tickets:macro_list": (_none, ""),
    "tenancy:organizations": (_none, ""),
    "console:inbox_list": (_none, ""),
    "console:inbox_create": (_none, ""),
    "console:portal_list": (_none, ""),
    "console:approver_list": (_none, "?q=e"),
    "console:portal_create": (_none, ""),
    "console:vigil_settings": (_none, ""),
    "console:sla_settings": (_none, ""),
    "console:sla_policy_list": (_none, ""),
    "console:sla_schedule_list": (_none, ""),
    "console:sla_policy_create": (_none, ""),
    "console:automation_home": (_none, ""),
    "console:rule_create": (_none, ""),
    "console:group_create": (_none, ""),
    "console:api_home": (_none, ""),
    "console:key_create": (_none, ""),
    "console:field_list": (_none, ""),
    "console:reqform_create": (_none, ""),
    "help:home": (_none, "?q=beta"),
    "help:suggest": (_none, "?q=beta"),
    "portals:default": (_none, ""),
    "notifications:list": (_none, ""),
    "dashboards:dashboard-list": (_none, ""),
    "dashboards:dashboard-options-saved-view": (_none, ""),
    "dashboards:dashboard-options-project": (_none, ""),
    "dashboards:dashboard-options-report-card": (_none, ""),
    "dashboards:widget-data": (lambda t: ["ticket_list"], ""),
    "items:item_list": (_none, ""),
    "items:item_create": (_none, ""),
    "items:kind_list": (_none, ""),
    "links:links-for": (lambda t: ["ticket", t.theirs.pk], ""),
    "links:links-search": (_none, "?type=ticket&q=beta"),
    "links:links-preview": (lambda t: ["ticket", t.theirs.pk], ""),
    "links:links-resolve-url": (_none, "?url=/tickets/{ticket}/"),
    "wiki:home": (_none, "?q=beta"),
    "wiki:tree": (_none, ""),
    "wiki:page_new": (_none, ""),
    "projects:project_list": (_none, ""),
    "projects:project_create": (_none, ""),
    "projects:rates": (_none, ""),
    "vigil_api:vigil-links": (_none, "?type=host&id=77"),
    "vigil_api:vigil-widget": (lambda t: ["needs_attention"], ""),
    "api:ticket-list": (_none, ""),
    "api:department-list": (_none, ""),
    "api:user-list": (_none, ""),
    "api:article-list": (_none, ""),
    "api:item-list": (_none, ""),
    "api:project-list": (_none, ""),
    "api:issue-list": (_none, ""),
    "api:time-list": (_none, ""),
    "reports:reports_home": (_none, ""),
    "reports:api_index": (_none, ""),
    "timetracking:report": (_none, ""),
    "crm:company_list": (_none, ""),
    "crm:today": (_none, ""),
    "crm:follow_up_new": (_none, ""),
    "crm:deal_list": (_none, ""),
    "crm:pipeline": (_none, ""),
    "crm:quote_list": (_none, ""),
    "crm:quote_new": (_none, ""),
    "crm:contract_list": (_none, ""),
    "client_reports:list": (_none, ""),
    "client_reports:create": (_none, ""),
    "client_reports:people": (_none, ""),
    "crm:contract_new": (_none, ""),
    "crm:invoice_list": (_none, ""),
    "crm:invoice_new": (_none, ""),
    "crm:receivables": (_none, ""),
    "crm:forecast": (_none, ""),
    "crm:deal_create": (_none, ""),
    "timetracking:report-csv": (_none, ""),
}

#: No rows of an organization: the person's own account, the instance's own
#: settings, or a plain form. Pages templates and tags are the instance's.
SHARED = {
    "civil-login",
    "civil-callback",
    "civil-settings",
    "civil-settings-page",
    "saml-login",
    "saml-acs",
    "saml-metadata",
    "accounts:register",
    "inbox:oauth_callback",  # test_oauth_views
    "accounts:login",
    "accounts:logout",
    "accounts:profile",
    "accounts:upload_avatar",
    "console:edition_settings",
    "console:field_create",
    "console:macro_create",
    "console:settings_home",
    "console:webhook_create",
    "console:saml_settings",
    "console:sla_schedule_create",
    "dashboards:dashboard-catalog",
    "links:links-types",
    "wiki:template_list",
    "wiki:template_create",
    "wiki:template_edit",
    "wiki:template_delete",
    "wiki:space_create",
    "vigil_api:vigil-widgets",
    "api:api-root",
    "api:schema",
    "api:docs",
    "reports:api_widgets",
    # Only write, and what they write is tested in test_api_scoping,
    # test_config_scoping and test_urls.
    "console:vigil_move_devices",
    "links:links-add",
    "links:links-remove",
    "notifications:read_all",
    "notifications:bulk",
    "notifications:email",
    "reports:report_create",
    "tenancy:switch_org",
    "tickets:saved_view_create",
    "tickets:ticket_bulk",  # changes only; test_bulk.py
    "tickets:ticket_duplicates",  # the requester's own; test_presence.py
    "wiki:preview",
    "tickets:ticket_rate_link",  # a signed link from an email; test_csat_link.py
    # For clients, by a token or as the quote's own contact; apps/crm/test_answers.py
    "quotes:logo",
    "quotes:quote",
    "quotes:quote_file",
    "quotes:billing",
    "quotes:invoice",
    "quotes:invoice_pay",
    "quotes:my_invoice_pay",
    "quotes:stripe_webhook",  # signed by Stripe; apps/crm/test_stripe.py
    "quotes:invoice_file",
    "quotes:my_invoice_file",
    "quotes:my_quote",
    "quotes:my_quote_file",
    # The consultancy's own, for the default organization's admins; apps/crm/test_quotes.py
    "crm:settings",
    "crm:settings_logo",
    "crm:stripe",
    "crm:accounting",
    "crm:accounting_connect",
    "crm:accounting_callback",
    "crm:accounting_off",
    "crm:accounting_again",
    "crm:accounting_log",  # rows of their own companies: apps/crm/test_accounting.py
    "crm:tax_rate_create",
    "crm:tax_rate_edit",
    "crm:catalog",
    "crm:catalog_create",
    "crm:catalog_edit",
    "crm:company_create",  # for the default organization's admins; apps/crm/tests.py
}


#: Lists whose page names no row even to its own organization's admin.
SILENT = {
    "client_reports:people",  # only of the company asked for; apps/crm/test_client_reports.py
    "crm:forecast",  # only sums; apps/crm/test_deals.py
    "crm:receivables",  # only what was sent; apps/crm/test_invoices.py
    "console:sla_settings",  # only numbers
    "tickets:customer_tickets",  # only what the reader sent in; test_ticket_scoping
    "tickets:dashboard",  # its tiles come from dashboards:widget-data
}


def url_names():
    def walk(resolver, prefix):
        for pattern in resolver.url_patterns:
            if isinstance(pattern, URLResolver):
                if pattern.namespace != "admin":
                    space = f"{pattern.namespace}:" if pattern.namespace else ""
                    yield from walk(pattern, prefix + space)
            elif pattern.name:
                yield prefix + pattern.name

    # The second factor is about the person signing in, never an organization.
    return {name for name in walk(get_resolver(), "") if not name.startswith("mfa:")}


class IsolationTests(OneOfEach):
    def setUp(self):
        super().setUp()
        org = self.org_b
        type(self.theirs).objects.filter(pk=self.theirs.pk).update(
            title="Beta ticket", resolution_due=timezone.now()
        )
        type(self.admin_b).objects.filter(pk=self.admin_b.pk).update(
            first_name="Beta", username="Beta"
        )
        type(self.inbox_b).objects.filter(pk=self.inbox_b.pk).update(name="Beta inbox")
        type(self.kind).objects.filter(pk=self.kind.pk).update(name="Beta kind")
        self.department = Department.objects.create(organization=org, name="Beta department")
        approver = self.person("betty", "customer", org)
        User.objects.filter(pk=approver.pk).update(first_name="Beta", approves_in=org)
        self.ref = (self.project.key, self.issue.number)
        self.sprint = self.project.sprints.create(name="Beta sprint")
        self.page.versions.create(number=1, title="Beta page", body="x")
        self.page.versions.create(number=2, title="Beta page", body="y")
        self.portal = Portal.objects.create(
            organization=org,
            name="Beta portal",
            slug="beta-desk",
            is_published=True,
            is_default=True,
        )
        self.policy = SLAPolicy.objects.create(organization=org, name="Beta SLA")
        self.sla_schedule = BusinessSchedule.objects.create(organization=org, name="Beta schedule")
        self.deal = Deal.objects.create(
            organization=org, title="Beta deal", stage=Stage.objects.first()
        )
        self.invoice = Invoice.objects.create(organization=self.org_b, subtotal=5)
        paid = Invoice.objects.create(organization=self.org_b, number="INV-1", status="paid")
        self.payment = Payment.objects.create(invoice=paid, amount=1)
        books = AccountingConnection.objects.create(provider="xero", remote_id="t")
        self.synced = books.rows.create(
            organization=self.org_b, kind="invoice", object_id=paid.pk, name="INV-1"
        )
        self.client_report = ClientReport.objects.create(
            organization=self.org_b, name="Beta report", recipients=["b@beta.example"]
        )
        self.contract = Contract.objects.create(
            organization=self.org_b,
            title="Beta contract",
            number="C-0001",
            status="active",
            start=timezone.localdate(),
        )
        self.quote = Quote.objects.create(
            organization=org, number="Q-1", title="Beta quote", valid_until=timezone.localdate()
        )
        self.activity = Activity.objects.create(
            organization=org,
            kind="task",
            subject="Beta follow-up",
            due_at=timezone.now(),
            owner=self.admin_b,
        )
        self.macro = Macro.objects.create(organization=org, name="Beta macro", body="x")
        self.rule = AutomationRule.objects.create(
            organization=org, name="Beta rule", trigger="on_reply", actions=[]
        )
        self.group = AssignmentGroup.objects.create(organization=org, name="Beta group")
        self.key = ApiKey.objects.create(organization=org, name="Beta key", user=self.admin_b)
        self.webhook = Webhook.objects.create(
            organization=org, name="Beta hook", url="https://b.example", events=["ticket.created"]
        )
        self.field = CustomField.objects.create(organization=org, label="Beta field")
        self.form = RequestForm.objects.create(organization=org, name="Beta form")
        self.note = Notification.objects.create(
            recipient=self.admin_b, verb="Beta note", ticket=self.theirs
        )
        # Someone who has since left the organization still owns the row.
        self.stale = Notification.objects.create(
            recipient=self.admin_a, verb="Beta note", ticket=self.theirs
        )
        message = TicketMessage.objects.create(
            ticket=self.theirs, author=self.admin_b, body="Beta reply"
        )
        self.attachment = Attachment.objects.create(
            ticket=self.theirs, message=message, file=self.file.file, original_name="beta.txt"
        )
        TicketMessage.objects.create(ticket=self.theirs, kind="system", body="Beta event")
        self.entry = TimeEntry.objects.create(
            ticket=self.theirs,
            user=self.admin_b,
            entry_date=timezone.localdate(),
            minutes=5,
            note="Beta work",
        )
        self.schedule = ReportSchedule.objects.create(
            report=self.report, created_by=self.admin_b, recipients="b@x.com"
        )
        add_link(
            self.admin_b, ("ticket", str(self.theirs.pk)), ("page", str(self.page.pk)), "relates_to"
        )

    def ask(self, name):
        """Status by method for organization B's row; what a request changed is undone."""
        url, answers = reverse(name, args=ROWS[name](self)), {}
        query = ROW_QUERIES.get(name)
        if query:
            url += query(self)
        body = {
            "projects:board_move": {"issue": self.issue.pk, "column": self.issue.column_id},
            "projects:backlog_rank": {"issue": self.issue.pk},
        }.get(name)
        kind = {"content_type": "application/json"} if body else {}
        for method, data in (("get", None), ("post", body), ("put", None)):
            with transaction.atomic():
                answers[method] = getattr(self.client, method)(url, data, **kind).status_code
                transaction.set_rollback(True)
        return answers

    def at_home(self, name):
        """Who sees Beta's rows there. The CRM is for the consultancy's staff only."""
        if not name.startswith(("crm:", "client_reports:")):
            return self.admin_b
        person = User.objects.filter(username="consultant").first()
        if person is None:
            person = self.person("consultant", "admin", self.org_a)
            person.memberships.create(organization=self.org_b)
            Activity.objects.filter(pk=self.activity.pk).update(owner=person)
        return person

    def test_every_url_is_classified(self):
        tables = [set(ROWS), set(LISTS), SHARED]
        self.assertEqual(sum(map(len, tables)), len(set.union(*tables)), "in two tables")
        self.assertEqual(url_names(), set.union(*tables))

    def test_another_organizations_row_is_404(self):
        for name in ROWS:
            with self.subTest(name=name):
                self.client.force_login(self.admin_a)
                theirs = self.ask(name)
                self.assertIn(404, theirs.values(), theirs)
                # A page that only takes a POST may answer a GET before looking.
                self.assertIn(theirs["get"], (302, 400, 404, 405), theirs)
                self.assertIn(theirs["post"], (404, 405), theirs)
                self.assertNotIn(theirs["put"], (200, 201, 204), theirs)
                self.client.force_login(self.at_home(name))
                ours = self.ask(name)
                self.assertLess(set(ours.values()) & {404, 500}, {404}, ours)

    def test_lists_leave_out_another_organizations_rows(self):
        silent = []
        for name, (args, query) in LISTS.items():
            url = reverse(name, args=args(self)) + query.format(ticket=self.theirs.pk)
            with self.subTest(name=name):
                self.client.force_login(self.admin_a)
                self.assertNotIn("Beta", self.text(url))
                self.client.force_login(self.at_home(name))
                if "Beta" not in self.text(url):
                    silent.append(name)
        # A list that names nothing even at home would prove nothing here.
        self.assertEqual(set(silent), SILENT)

    def text(self, url):
        answer = self.client.get(url, follow=True)
        self.assertLess(answer.status_code, 500)
        body = b"".join(answer.streaming_content) if answer.streaming else answer.content
        return body.decode()

    def test_a_made_up_id_is_404_as_well(self):
        # The same answer as for another organization's row, so neither tells.
        self.client.force_login(self.admin_a)
        gone = self.client.get(reverse("reports:report_page", args=[uuid.uuid4()]))
        theirs = self.client.get(reverse("reports:report_page", args=[self.report.pk]))
        self.assertEqual((gone.status_code, gone.content), (theirs.status_code, theirs.content))
