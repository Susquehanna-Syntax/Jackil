# Code map

Where to start reading when you want to change or trace something. Each entry names a
file and the function to open. `apps/ui/test_code_map.py` fails when one of them moves,
so this page stays right.

## The parts

| Folder | What it is |
|---|---|
| `config/` | Settings, addresses, and which optional features are on (`config/features.py`) |
| `apps/<name>/` | One feature each: its tables, pages and background work |
| `templates/`, `static/` | Pages: plain templates, CSS and JavaScript, no build step |

Inside an app: `models.py` has the tables, `views.py` the pages, and a service module the
rules. Views, the API and background jobs all go through the service module. Change a rule there and it
holds everywhere.

## A ticket

1. It is created on the web by `apps/tickets/views.py` `ticket_create()`, from an email by `apps/inbox/ingest.py` `ingest_email()`, or through `apps/api/views.py`.
2. `apps/tickets/signals.py` `emit_ticket_created()` announces it. Nothing else has to know who listens.
3. Those who listen each have a `receivers.py`: `apps/sla/receivers.py` starts the clocks, `apps/automation/receivers.py` runs the rules, `apps/notifications/receivers.py` writes the emails, `apps/api/receivers.py` calls the webhooks.
4. Later changes go through `apps/tickets/services.py`: `post_message()`, `assign_to()` and `change_status_and_priority()`. They write the history and announce the change. Never set `ticket.status` by hand.

`apps/tickets/events.py` lists everything that is announced.

## An email

* **In:** `apps/inbox/poller.py` `poll_inboxes()` fetches it and `ingest_email()` puts it on a ticket. How it finds the ticket is in `_find_ingest_ticket()`.
* **Out:** `apps/notifications/email.py` writes it to a queue in the database. `apps/inbox/email_service.py` `process_due()` sends the queue, and tries again when a mail server does not answer.

## An automation rule

`apps/automation/engine.py` `run_rules()` finds the rules for an event, `rule_matches()` checks the conditions, and `apply_actions()` does the work. A new action is a function beside `_add_tag_action()` and a line in `_ACTION_HANDLERS`.

## SLA clocks

`apps/sla/service.py`: `apply_sla()` sets the two due times, `pause_sla()` and `resume_sla()` stop and start them, `check_warnings()` and `check_and_flag_breaches()` run every minute or so.

## Clients, quotes, contracts and invoices

* `apps/crm/quotes.py`, `apps/crm/contracts.py` and `apps/crm/invoices.py` hold the rules, one file each.
* The way from a deal to its invoice, shown on each of them, is `apps/crm/chain.py` `chain()`.
* A company's tabs are `apps/crm/company_page.py`, the Today page is `apps/crm/today.py`, and what each list searches and sorts by is `apps/crm/tables.py`.
* An invoice for a contract is drafted by `apps/crm/drafts.py`.
* `apps/crm/stripe.py` takes card payments. `apps/crm/accounting/sync.py` `run()` sends invoices to QuickBooks or Xero.

## Jobs that run by themselves

`apps/sla/management/commands/run_scheduler.py` starts every one and says how often. Each is a command of its own, in the `management/commands/` folder of its app, so you can run one by hand: `python manage.py check_sla`.

## The page itself

* **Sections of an area**, in the sidebar and as tabs: `apps/console/templatetags/sections.py` `_pages()`.
* **Tabs without a page load:** `static/js/jackil-swap.js`, for any link inside `data-swap`. A script that sets up a page does it again on the `jackil:page` event.
* **A question first:** put `data-confirm="Delete it? It cannot be undone."` on a form or button, and `data-danger` when it cannot be undone (`static/js/jackil-ui.js`).
* **Calendars and dropdowns:** `static/js/shared/`, for every date field and `<select>` by itself. These files come from the design-language repo; change them there.

## Who may see and change what

* **Which organization:** `apps/tenancy/middleware.py` `CurrentOrganizationMiddleware` decides it from the address, the session or the person's home, never from a form. Read rows with `Model.objects.for_org(request.organization)`.
* **Which tickets:** `apps/tickets/permissions.py`, starting with `can_view_ticket()` and `visible_messages()`.
* **Which clients:** `apps/crm/access.py` `sees_crm()` and `companies_of()`.
* `apps/tenancy/tests/test_isolation.py` fails for a new address until someone has said who may open it.

## Calling other servers

`apps/api/outbound.py` `open_url()` is the one way out for an address somebody typed in. It refuses the local network unless that is allowed. `apps/vigil/client.py` `VigilClient` talks to Vigil.
