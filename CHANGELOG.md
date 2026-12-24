# Changelog

All notable changes to this project are documented in this file. The format is
based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## 2027.1.0

### Upgrade notes

- #9: **Production compose is now the default; development uses
  `docker-compose.dev.yml`, and `DEBUG` is off by default.** The production
  `docker-compose.yml` pulls the published image and reads its settings from
  `.env`. Coming from the old file, before the first start:
  1. `cp .env.example .env` and fill it in.
  2. The database keeps its old password until you change it. Either set
     `POSTGRES_PASSWORD=jackil123` for now, or run
     `docker compose exec db psql -U jackil -c "ALTER USER jackil PASSWORD 'new-password'"`.
  3. Uploads used to live in `./media` in the checkout. Copy them in:
     `docker compose cp ./media/. web:/app/media/`, then run the `chown`
     command below.
- **The certificate of an IMAP server is now checked.** An inbox on a mail server
  with a self-made or expired certificate stops being polled, and its last poll
  status says so. Give the server a valid certificate, or set
  `IMAP_VERIFY_CERTIFICATES=0`.
- #10: **The image no longer runs as root.** It runs as UID 10001, so a media
  volume from an older version has to change owner once:
  `docker compose run --rm --no-deps -u root --entrypoint chown web -R 10001:10001 /app/media`.
  Until then the container stops at start and prints this command.
- #9: **Sign-in needs https when `DEBUG` is off.** Session and CSRF cookies are
  marked Secure. If people reach Jackil over plain http, set
  `SECURE_COOKIES=0`.

- #15: **Ticket keys are now readable numbers.** `TKT-1042` replaces `#1042` on
  screen and in email subjects. An existing ticket keeps its number (`#42`
  becomes `TKT-42`), links do not change, and replies to old `[#42]` subjects
  still land on the ticket. Set `TICKET_KEY_PREFIX` **before** upgrading if you
  want a prefix other than `TKT`.

- #12: **Mailbox passwords are encrypted** in the database. The key is created in
  `/app/data`; back up the key in `/app/data` together with the database, or set
  your own key in `JACKIL_ENCRYPTION_KEY`. Without a volume there, the key is
  derived from `SECRET_KEY`, so keep that unchanged.

- #9: **Debug mode is off by default, and a server refuses a weak
  `JACKIL_SECRET_KEY`**: one under 50 characters or starting with
  `django-insecure-`. **If yours is short, set a new one and put the old one in
  `JACKIL_SECRET_KEY_FALLBACKS`**, or two-factor sign-in and stored passwords
  stop working; everyone signs in again once. New installs can leave it empty:
  Jackil makes one and keeps it in the `app_data` volume. Development needs
  `JACKIL_DEBUG=1`.

- #17: **Settings have `JACKIL_` names**: `JACKIL_DEBUG`, `JACKIL_SECRET_KEY`,
  `JACKIL_ALLOWED_HOSTS`, `JACKIL_TRUST_PROXY` (was `TRUST_X_FORWARDED_PROTO`)
  and `JACKIL_DB_*`. The old names still work but warn; Jackil logs which ones
  to rename. A later release removes them.

- #15: **Ticket tags are lowercase and listed alphabetically**: `VPN` and `vpn`
  are now the same tag. The upgrade converts the tags you have; the tag
  migration is one-way. The API still reads and writes them as one
  comma-separated string.

- #20: **API keys are stored as hashes.** Existing keys keep working, but the
  full key can no longer be shown again; lists show its first 8 characters. New
  keys start with `jk_`.
- #19: **Sign-in limits wrong guesses**: 5 per account and 20 per address in 15
  minutes, for passwords and second-factor codes. Behind a proxy only the
  per-account limit applies unless you set `TRUST_X_FORWARDED_FOR=1`.

- #13: **Replies by email go through a queue.** They are sent by the scheduler
  within a minute, and retried for about 14 hours if the mail server is down.
  The `scheduler` service does this for you. **If you run the jobs from cron,
  add `python manage.py process_outbox`**, every minute; without it no reply
  leaves Jackil.
- #45: **Customers are emailed when staff resolve or close their ticket**, and
  assignees when a customer answers. Set `NOTIFY_STATUS_EMAILS=0` to keep
  status changes to yourselves. Replies posted through the API are now emailed
  like those on the website, and customers no longer get a copy of their own.

- #16: **Organizations.** Everything you have moves into one organization called
  Default during the upgrade; nothing changes on screen yet. The upgrade
  touches every ticket row once, so on a large install it takes a while.
- #16: Staff can work in several organizations and switch between them from the
  sidebar. They see one organization's tickets at a time; a customer only ever
  sees their own. Add people to an organization in the admin.
- #16: Each organization has its own settings, ticket numbers, API keys, reports,
  wiki, items and projects. An API key works only in its own organization.
- #16: Customers of an organization open it at `/o/<slug>/`. It can also have its
  own domain: set it in the admin, add it to `JACKIL_ALLOWED_HOSTS` and point its
  DNS at Jackil. Civil and SAML sign-in need that domain registered with the
  identity provider too. Plain addresses keep working.

- #42: **Webhook deliveries are signed.** Each webhook has a secret, encrypted in
  the database, and the migration gives one to every existing webhook. Receivers
  should check `X-Jackil-Signature` and `X-Jackil-Timestamp` before trusting a
  POST (see the README). The full secret is shown once, when the webhook is
  created or its secret rotated; lists show its last 4 characters.

- #42: **Webhooks no longer follow redirects.** A redirect used to turn the POST
  into a GET without the event. If a webhook's last status is `http 301` or
  similar, enter the address it redirects to.

- #44: **Files on a staff reply are emailed to the customer.** One email carries up to
  20 MB (`OUTBOUND_ATTACHMENT_BUDGET`), or 2 MB through Microsoft 365. The rest
  are listed in it with a link to the ticket. The link starts with `SITE_URL`,
  so set that to the address your customers use.

- #48: **Warnings before a missed SLA target start with the upgrade.** Each open ticket that
  has already used 75% of its time gets one warning at the first SLA check. To avoid that,
  start only the `web` service, set "Warn at" to 100 in your SLA policies, then start the rest.

### Changed

- **Tabs change without loading the page again**, in tickets, projects, reports, clients and
  settings. The sidebar lists the sections of each area under its name.
- **Our own dialogs, dropdowns, calendar and clock** instead of the browser's. A question says
  what the button does, what cannot be undone is red, and long dropdowns have a search.
- **Forms use the whole width** of the screen, with fields beside each other.

### Fixed

- Customers see the pictures and files a published guide shows them; they got an error.
- A customer's reply by email sets off "Reply added" rules, as one in the portal does. If
  it reopens the ticket, "Status changed" rules and webhooks hear of that too.
- **Pinned packages:** the image installs exactly the versions in `requirements-lock.txt` and checks each file's hash. (#17)
- Editing a webhook, a custom field or a request form saves again. The Delete
  button's form ended the page's own form early, so Save did nothing.

### Added

- **A help center's link opens it on its own**, without Jackil's menu, also for people who
  are signed in. **Help Center** in the menu still shows it inside Jackil, where admins arrange it.
- **Help centers can be public.** Tick "Anyone with the link can read it" and people
  read its published guides without an account, as with Vigil's status pages. Opening a
  ticket still asks them to sign in, and internal pages never show. It is off until you
  tick it. **Help Center → All help centers** lists them with their links; SQSY Business
  can have several.
- **A new notifications page**: unread or all of them, by day, with a search, and tick
  several to mark or delete them together. Which ones also come by email moved there
  from your profile.
- **One window for picking people and things**, with a search: approvers, assignees,
  requesters, macros, forms, help sections and what a report covers.
- **Client reports** (SQSY Business), as in Vigil. Under **Reports → Client reports**, choose
  a client, what they get to see, which charts, and who gets it. Every month each person
  gets their own email about the month before: tickets, how fast you answered, hours used
  of their contract, ratings. Look at a month first, print it, or send it at once. A cron
  setup needs `python manage.py crm_client_reports` every hour.
- **Building a report takes three steps**: what it covers, its charts, and who sees it. Add
  several charts at once and drag them into order. A new report is kept only when you
  save it, and the list of reports has a search.
- **A Scrum board shows every issue when no sprint is running**, and an issue dragged from
  the backlog to the board joins the running sprint.
- **Drag cards on project boards, backlogs and the deals board** also by touch, with a
  gap where the card will land.

- #44: **Replies are sent as HTML too**, with links that can be clicked. The plain text stays as it was.
- **CRM: figures** (SQSY Business). Dashboard widgets for the pipeline, win rate, monthly recurring
  revenue, money received, overdue invoices, top clients and utilization, and report cards for
  revenue by month and client, deals by source, contract hours and what is owed by age, each with
  CSV. Everybody sees the companies they work for, on dashboards and reports of your own organization.
- #53: **Approvals.** A ticket can wait until the people you choose approve it, one of
  them or all of them, with its SLA clock paused. Ask on the ticket, set it on a request
  form, or let an automation rule ask. Approvers are told by email; nobody
  approves their own request. Afterwards the ticket is open again, whatever they said.
  Admins can let chosen customers approve too, under Settings, Approvers: they see only the
  tickets they are asked about, without internal notes, and cannot reply.
- #52: **Watch a ticket.** Staff can follow a ticket they are not assigned to and are
  notified of its replies.
- #48: **A warning before an SLA target is missed.** At 75% of the time, or what the policy
  says, whoever has the ticket is told in Jackil and by email; if nobody has it, the members
  of its department are. A policy can also have a number of hours per month, and shows how
  much billable time its tickets have used. `check_sla --dry-run` no longer changes tickets.
- #48: **Holidays and a schedule for each SLA policy.** A policy can use its own working
  hours and holidays, and the SLA clock stands still on those days. Set them up under
  Settings, SLA, Manage schedules and holidays.
- **Ratings by email**: the email about a resolved ticket has a link for each score, so
  customers without an account can rate too.
- #52: **Merge and split tickets.** The conversation, files, logged time and tags move to the
  ticket that stays, and email replies follow. Tickets of different people are only merged
  when the agent confirms that they may read each other's messages. Splitting moves chosen
  messages to a new ticket. `SHOW_MERGED_LINK_TO_CUSTOMERS=1` tells customers the number.
- #52: **Parent and child tickets.** Finishing a parent asks what to do with open children.
- #52: **Change many tickets at once** from the list: status, priority, assignee, tag, merge.
- #52: **Who else is looking** at a ticket is shown to staff, and a new ticket that looks like
  an open one of the same person gets a hint.
- #57: **Accounts from Entra ID or LDAP.** `manage.py sync_directory` creates and updates
  accounts, makes the members of two groups agents and admins, and can switch off accounts
  of people who left. `DIRECTORY_SYNC_EVERY_MINUTES` runs it on a schedule. New
  dependency: `ldap3`. See `docs/guides/directory-sync.md`.
- #57: **Tickets from Zammad and Freshdesk.** `manage.py import_zammad` and `import_freshdesk` read
  tickets with their messages, notes, files, people and dates from the other help desk's API, for
  any organization, with a dry run first. Each ticket comes once, and nobody is emailed. See
  "Imports" in the README.
- #57: **CSV imports.** `manage.py import_contacts` and `import_items` read a client's
  contacts and items, for any organization, with a dry run first.
- #56: **More of the API.** Read departments, users, help center articles and items, add
  files to a ticket and download them. Email addresses of users are for admins only.
- #56: **More webhook events**: replies, status and priority changes, missed SLA targets
  and ratings. A webhook can listen for several, or for all of them. Payloads carry the
  ticket's key. `ticket.updated` still works; its new name is `ticket.status_changed`.
- #56: The API also lists projects, their issues, and logged time (`/api/v1/projects/`,
  `/api/v1/issues/`, `/api/v1/time/`). They are read only.
- **API reference**: staff can read and try the API at `/api/v1/docs/`; its OpenAPI schema
  is at `/api/v1/schema/`.
- **Ticket types**: incident, request or change. A request form sets the type of its
  tickets, and the list and the API can filter by it.
- **CRM: one place for each step** (SQSY Business). Today, Companies, Deals, Quotes, Contracts
  and Invoices are tabs, and each company has the same ones. Today shows your follow-ups, what
  is owed to you, quotes waiting for an answer and contracts that end soon. A deal, its quote,
  contract and invoice link to each other. Lists can be searched and sorted, and changing tabs
  does not load the whole page again.
- **CRM: companies and contacts** (SQSY Business). Keep each client's status, account
  owner, billing details and contacts, and see their recent tickets in one place. A
  client is an organization, so adding one gives it its own ticket keys. Staff see the
  companies whose team they are on, and a client's ticket links to its company.
- **CRM: activities and follow-ups** (SQSY Business). Log calls, meetings and emails
  with a client, plan follow-ups, and be reminded in Jackil and by email when one is
  due. Each company has one timeline with its activities and tickets.
- **CRM: sales pipeline** (SQSY Business). Drag deals from lead to won or lost, with
  one-time and monthly amounts, and see what the open ones should bring in each of the
  next six months. Winning a deal makes the company a client. `CRM_CURRENCY` sets the
  currency.
- **CRM: quotes** (SQSY Business). Write a quote from a price list of your services, with
  one-time and monthly lines, discounts and tax, and open it as a PDF with your logo.
  Quotes are numbered without gaps, and one that was sent is only replaced by a new
  version. New dependency: `fpdf2`.
- **CRM: quotes your client answers online** (SQSY Business). Email a quote with its PDF
  and a private link, where the client accepts or declines it without signing in. An
  accepted quote wins its deal and can start a project. Contacts also find their quotes
  in the portal.
- **CRM: contracts and retainers** (SQSY Business). Agree on hours every month, a block of
  hours, a fixed fee or monthly services. Billable time on the company's tickets counts
  against the hours, and staff are told at 75%, 90% and 100% and before a contract ends
  or renews. The company's primary and billing contacts see the hours used in the portal.
- **CRM: invoices** (SQSY Business). Contracts draft theirs every month with the fee, services
  and hours beyond the contract, together with other billable time and the one-time lines of
  accepted quotes. Nothing is billed twice. Send them as a PDF with a link, record payments,
  write credit notes, remind clients of late ones and see who owes what.
- **CRM: card payments** (SQSY Business). Connect a Stripe account under CRM settings, and
  clients can pay an invoice by card from its email or their Billing page. They pay on
  Stripe's page; the payment is written down here by itself.
- **CRM: accounting** (SQSY Business). Connect QuickBooks Online or Xero under CRM settings:
  invoices, voids, credit notes and payments go there by themselves, with a log of what
  was sent and what was refused. Refunds are entered there by hand.
- #50: **Macros fill in the ticket.** Placeholders such as `{{requester.first_name}}` and
  `{{ticket.key}}` are replaced when a macro is inserted. The macro form lists them.
  A macro can also set the status and priority, assign the ticket and add tags; that
  happens when the reply is sent, and the reply box shows it before.
- #49: **Log a ticket for someone else.** Staff pick who a new ticket is for, or add a
  new contact, and say whether it came by phone or in person. The ticket shows up under
  that person's tickets and names who logged it. The requester can be changed on the
  edit page, and replies then go to the new one.
- `X-Jackil-Timestamp`, `X-Jackil-Signature` and `X-Jackil-Delivery` on webhook
  POSTs, a per-webhook signing secret with rotation in the console, and receiver
  verification steps in the README. (#42)
- `key` on tickets in the API. (#15)
- `HSTS_SECONDS` and `HSTS_INCLUDE_SUBDOMAINS` (off by default), `LOG_LEVEL`
  and `DB_CONN_MAX_AGE`. Logs go to standard output. (#17)
- CC and BCC on replies. Whom a customer copies when answering our email
  stays on the ticket and gets the replies. On a new ticket staff are offered
  those addresses instead, because its sender can be forged. Staff can change the
  list above Send, and add BCC, which only staff see. (#44)
- Emails to staff when a ticket is assigned to them, and when a new ticket in a
  department has nobody: to the department's members (set in the Django admin), or
  every agent if it has none. Everyone can turn each kind off in their profile.
  (#45)
- An audit log of ticket and project changes with CSV export, part of SQSY
  Business. (#14)
- Automation rules can send an email (`send_email`) and call another system
  (`webhook`), with placeholders such as `{{ticket.key}}`. A rule's
  webhook reaches this server's own network only with
  `AUTOMATION_WEBHOOK_ALLOW_PRIVATE=1`. (#51)
- Microsoft 365 mailboxes: connect an inbox with a Microsoft sign-in from
  Settings, Email. The setup is in `docs/guides/m365-oauth.md`. (#46)
- Gmail and Google Workspace mailboxes connect the same way, with a Google
  sign-in. The setup is in `docs/guides/gmail-oauth.md`. (#46)
- Each inbox can set the department, priority and assignee of the tickets it
  opens. (#46)
- A Content-Security-Policy: the browser runs no script that is not Jackil's
  own. Fonts are served by Jackil instead of Google. If something you rely on is
  blocked, `CSP_ENABLED=0` turns it off. (#28)
- Ticket, portal and dashboard pages are marked for translation. No other
  language ships yet. (#58)
- Time tracking on tickets: log time by hand or with a timer, with a billing rate
  per person (set in the Django admin) and a time report by agent, department,
  organization or billable. CSV export is part of SQSY Business. (#47)
- SLA policies: separate targets for an organization, a department or both, with
  a default policy for everything else. Existing targets become the default
  policy. Moving an open ticket to another department recalculates its
  deadlines. (#48)
- The report card **Tickets by client** counts what each client company opened,
  had solved and still has open. It comes with the CRM. (#55)
- Dialogs have a header in the color of the page, and a red one when the main
  button deletes something.
- Reports by email, daily or weekly, with each card attached as CSV, and three
  new cards: agent performance, backlog age and department breakdown. From
  cron, add `python manage.py send_scheduled_reports`. (#55)
- Time-based automation rules: close tickets that have been resolved or pending
  for a while, remind, or flag unassigned ones. The `scheduler` service runs
  them; from cron, add `python manage.py run_automation_timers`. (#51)
- Assignment groups: a rule can hand tickets to a group's agents in turn or to
  whoever has the fewest. (#51)
- `manage.py backup` and `manage.py restore_backup`: the database and uploads in
  one archive, with an optional copy to S3. (#22)
- The image has no compiler and is checked before it is published. (#10)
- `.env.example` and a production compose file. (#9)
