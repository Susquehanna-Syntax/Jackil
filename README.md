# Jackil

Free and open-source service desk and work tracker for one organization with
departments: tickets, projects, a wiki and an inventory of items, all linked
to each other. Built with Django, on the SQSY design language shared with
Vigil.

**Full documentation:** open [`docs/wiki.html`](docs/wiki.html) in a browser
for a single-page guide covering setup, day-to-day use, and the API.

## Tech Stack

- **Backend:** Django 5.2 (LTS) + Django REST Framework
- **Database:** PostgreSQL (production) / SQLite (zero-dependency local dev)
- **Front end:** server-rendered templates and plain JavaScript, no build step
- **Static:** WhiteNoise
- **Background work:** management commands (`poll_inbox`, `check_sla`) via cron,
  with no Celery or Redis dependency
- **Containerization:** Docker + Docker Compose (amd64 and arm64 images)

## Features

### Tickets and email
- One conversation per ticket: public replies, internal notes (agents only),
  inbound and outbound email, and system events
- File attachments on messages, with access-controlled downloads
- Two-way email: per-inbox SMTP/IMAP, `poll_inbox` threads inbound mail onto
  tickets (plus-address token or `[#id]` subject), replies email the requester
- SLA policies per organization and department, with targets per priority on a
  business-hours schedule, breach detection and escalation (`check_sla`), due
  dates
- Custom fields and request forms; automation rules and canned-response macros
- Saved views, global search, in-app notifications

### Projects
- One screen per project with **Board**, **Reports** and **Settings** tabs; the
  backlog and sprint planning sit under the board, and a List view filters
  every issue as you type
- Issue keys (`OPS-12`), columns per project, story points, sub-tasks and a
  velocity chart

### Wiki
- Built like the SQSY website docs: a home with search, space cards,
  Recently updated and Needs attention (stale pages, pages with no owner,
  pages linked to open tickets)
- Pages with an always-visible page tree you can filter, On this page, the
  page's links, Previous and Next, and an owner
- Markdown with a side-by-side preview, history and diffs, templates and
  attachments; suggested articles on tickets

### Dynamic Links and Dynamic Items
- Link anything to anything: a ticket to an issue, a page to a Dynamic Item, a
  Vigil host to a ticket. The link picker asks how things are related first,
  has a coloured tab per type, and previews what you pick before you link it
- **Dynamic Items:** what your organization tracks, with a coloured tab per
  kind, quick filters (warranty ending, mine, no owner, open tickets) and
  custom fields. With Vigil linked, hosts and devices come live from Vigil,
  which keeps the only copy: new devices are created in Vigil, and existing
  device items move there with their links
- Every list filters as you type; there is no Filter button

### Dashboards and reports
- Dashboards built from widgets: counts, charts, gauges and tables over
  tickets, projects and, when linked, Vigil hosts
- Saved reports with sources, a date range and a grid of charts

### Help center and portals
- A Help center that starts with a search box (guides and forms appear as you
  type), Open a ticket and Fill out a form
- Admins pin the forms and help sections customers see before they search,
  and drag them into order, on the page itself
- A portal for each department with its own name, colours and request forms;
  customers see their own requests and never see Vigil data or costs

### Vigil integration
- With a Vigil integration key (`vjk_`), or a Vigil SQSY Business scoped API
  key (`vsk_`) to limit Jackil to some sites, Jackil reads hosts, tasks,
  playbooks, runs, automations and devices from Vigil. Agents link them to
  tickets and put them on dashboards; Vigil shows what links to its objects.
- When a Vigil admin ticks **Can change devices** on Jackil's key, Jackil
  creates devices in Vigil and moves its own device items there. Jackil never
  runs tasks in Vigil.

### SQSY Business
Unlocked by an SQSY Business licence on the Vigil instance Jackil is linked
to; Jackil verifies the licence itself.
- SAML single sign-on
- Portal branding, CSV export, audit log, CSAT ratings

### REST API
- Token-authenticated REST API (`/api/v1/`) with outbound webhooks, per-user
  and anonymous rate throttling, and a bounded page size (`?page_size=`)

## Quick Start (local dev, SQLite — no Postgres needed)

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-lock.txt -r requirements-dev.txt

# .env (gitignored) — minimal local config
cat > .env <<'ENV'
JACKIL_DEBUG=1
USE_SQLITE=1
JACKIL_SECRET_KEY=dev-only-change-me
ENV

python manage.py migrate
python manage.py createcachetable
python manage.py seed_demo --fresh   # demo departments, users, tickets, KB, forms
python manage.py runserver
```

Visit `http://localhost:8000`. Demo logins: `admin` / `admin12345` (admin),
`aria` / `password123` (agent), `jordan` / `password123` (customer).

### Run with Docker (PostgreSQL)

```bash
# Development: builds from the checkout, source bind-mounted, Postgres on 5432
docker compose -f docker-compose.dev.yml up --build
```

### Run in production

The default `docker-compose.yml` runs the published image: no source mount,
no published database port, and it refuses to start without a database
password. Secrets live in `.env` (gitignored), never in the compose file.

```bash
cp .env.example .env   # then edit: POSTGRES_PASSWORD, JACKIL_ALLOWED_HOSTS, ...
docker compose up -d
```

The names `DEBUG`, `SECRET_KEY`, `ALLOWED_HOSTS`, `TRUST_X_FORWARDED_PROTO` (now
`JACKIL_TRUST_PROXY`) and `DB_*` from earlier releases still work. Jackil logs
which ones to rename; a later release will remove them.

Jackil makes its own `JACKIL_SECRET_KEY` on first start and keeps it in the `app_data`
volume. If you set one, it needs at least 50 characters. When you change it, put
the old one in `JACKIL_SECRET_KEY_FALLBACKS` so stored passwords and two-factor sign-in
keep working.

With `JACKIL_DEBUG=0`, the default, sign-in needs https. On a plain http network, set
`SECURE_COOKIES=0` in `.env`.

Upgrade by setting `JACKIL_TAG` in `.env` and running `docker compose up -d`
again; data persists in the named volumes.

### Self-service sign-up

`/accounts/register/` is off unless `ALLOW_REGISTRATION=1`. Staff create
accounts, and email requesters get one when their first mail arrives. When it
is on, an address that already has an account can't be registered again, and
passwords go through Django's password validators.

### Behind a reverse proxy / external hostname

When Jackil is reached through a proxy or a hostname other than `localhost`,
set both env vars so Django accepts logins and other POSTs:

```bash
JACKIL_ALLOWED_HOSTS=jackil-tail.kingdom.local,help.acme.com
CSRF_TRUSTED_ORIGINS=https://jackil-tail.kingdom.local,https://help.acme.com
```

`CSRF_TRUSTED_ORIGINS` must include the scheme. Without it, POSTs fail with
`Forbidden (Origin checking failed … does not match any trusted origins.)`.

When the proxy terminates TLS, also set `JACKIL_TRUST_PROXY=1` and have it
send `X-Forwarded-Proto` (SAML needs to know the request was https). The full
settings reference and a production compose file are in the wiki
(`docs/wiki.html`, Configuration and Deployment).

Sign-in allows 5 wrong guesses per account and 20 per address in 15 minutes.
Behind a proxy every request seems to come from the proxy, so with
`JACKIL_TRUST_PROXY=1` only the per-account limit applies. If your proxy
adds the client's address to `X-Forwarded-For` (nginx with
`proxy_add_x_forwarded_for`, Caddy, Traefik), also set
`TRUST_X_FORWARDED_FOR=1` to bring the per-address limit back. Only set it when
the proxy is the only way in: anyone who can reach Jackil directly can write
that header.

## Background jobs (cron)

`docker compose up` starts a `scheduler` service that runs these jobs on an
interval, so out of the box mail is polled, queued replies are sent, SLA
breaches are flagged, time-based automation rules run and webhooks are sent
with no extra setup. Outside Docker,
run the loop yourself:

```bash
python manage.py run_scheduler   # polls inboxes, sends replies, checks SLAs, runs timer rules, sends webhooks
```

or cron the commands:

```bash
python manage.py poll_inbox        # fetch inbound email over IMAP
python manage.py process_outbox    # deliver queued replies, retrying failures
python manage.py check_sla         # warn before SLA targets are missed, flag breaches and escalate
python manage.py run_automation_timers  # time-based automation rules
python manage.py send_scheduled_reports  # queue the reports that are due
python manage.py crm_reminders     # CRM: follow-ups that are due, old quotes, contracts
python manage.py crm_generate_invoices # CRM: draft invoices that are due, remind of late ones
python manage.py crm_client_reports # CRM: email clients their monthly report
python manage.py crm_accounting_sync # CRM: send invoices and payments to QuickBooks or Xero
python manage.py sync_directory    # accounts from Entra ID or LDAP: docs/guides/directory-sync.md
python manage.py deliver_webhooks  # POST queued webhooks, off the request
```

The intervals default to 60 s for inbox polling (queued replies are sent as
often), 300 s for SLA checks and 15 s for webhooks; time-based rules and
scheduled reports are checked every minute. Change the first three with
`JACKIL_POLL_INBOX_SECONDS`, `JACKIL_CHECK_SLA_SECONDS` and
`JACKIL_WEBHOOK_SECONDS`, or the command's `--inbox-seconds`, `--sla-seconds`
and `--webhook-seconds` flags. Failed replies and webhooks are retried with a
growing backoff.

## Imports

```bash
python manage.py import_contacts --csv contacts.csv --organization acme --dry-run
python manage.py import_items --csv laptops.csv --kind laptop --dry-run
```

Contacts need an `email` column and may have `first_name`, `last_name` and
`phone`; an import fills in what is empty and never changes staff. Items need a
`name` and may have `owner_email`, `department`, `vendor`, `warranty_end`
(`YYYY-MM-DD`), `notes`, `attributes` (`Key: value` lines or JSON) and
`vigil_host_id`; an import overwrites what the file has a value for. Leave out
`--organization` for the default organization, and `--dry-run` to save. Rows
with a mistake are listed and skipped, and running a file again adds nothing
twice. Nobody is emailed.

```bash
ZAMMAD_TOKEN=... python manage.py import_zammad --url https://help.example.com --dry-run
FRESHDESK_API_KEY=... python manage.py import_freshdesk --url https://acme.freshdesk.com --dry-run
```

These read every ticket the key can see, with its messages, private notes and
files. Requesters become contacts; tickets and answers go to staff here with the
same email address, so create those accounts first. Each ticket comes once:
running it again brings only what is new over there, not later changes to a
ticket that is here already. Nobody is emailed, and no webhook, automation rule
or SLA clock starts for them. Rules that wait for a number of hours count from
the day of the import, so look at yours before you import open tickets. A file
over `MAX_ATTACHMENT_SIZE` is left out, and named in a note on its ticket. A
customer who answers an old email from there opens a new ticket here.

Accounts from Entra ID, Active Directory or another LDAP server:
`docs/guides/directory-sync.md`.

## Backups

```bash
docker compose exec web python manage.py backup
```

writes one archive with the database and all uploads to `/app/data/backups`
(set `BACKUP_DIR` to change it) and deletes archives older than 14 days
(`BACKUP_RETENTION_DAYS`), always keeping the newest. Run it from cron: nothing
runs it for you. With `BACKUP_S3_BUCKET` set, and optionally `BACKUP_S3_PREFIX`,
each archive is also copied to S3, using the usual `AWS_*` variables.

Archives hold customer data and password hashes, so store them like the
database itself. They do **not** hold the encryption key. Keep a copy of
`/app/data/encryption_key` (or `JACKIL_ENCRYPTION_KEY`) and of
`/app/data/secret_key` (or `JACKIL_SECRET_KEY`) somewhere else, and copy the archives off this machine: they sit on the same
disk as the data they protect.

To restore, stop Jackil first:

```bash
docker compose stop web scheduler
docker compose run --rm web python manage.py restore_backup /app/data/backups/<archive> --yes
docker compose up -d
```

This **replaces** the database and all uploads, then runs the migrations, so a
backup from an older version can be restored on a newer one. Only restore
archives you trust: one controls everything in the database. Without `--yes` it
only prints what it would do.

## Verifying webhook deliveries

Every delivery is signed with the webhook's secret, shown once in the console
when the webhook is created and again when its secret is rotated (Console →
API & Webhooks → the webhook). Besides `Content-Type` and `X-Jackil-Event`, the
POST carries:

- `X-Jackil-Timestamp` — Unix seconds at send time.
- `X-Jackil-Signature` — `sha256=<hex>`, the HMAC-SHA256 of `"<timestamp>." + body`.
- `X-Jackil-Delivery` — a UUID for the delivery, to drop duplicates.

Check all of it before acting on a payload:

1. Reject the POST unless `abs(now - timestamp) <= 300`, so a captured request
   cannot be replayed after five minutes.
2. Recompute the HMAC over `timestamp + "." + body`, with `body` the raw request
   bytes — re-encoding the JSON changes the signature.
3. Compare digests with `hmac.compare_digest`, never `==`.
4. Drop a repeated `X-Jackil-Delivery`: a retry carries the same id and body with
   a new timestamp and signature.

```python
import hashlib
import hmac
import time


def verify(secret, headers, body):  # body: raw request bytes
    timestamp = headers["X-Jackil-Timestamp"]
    if abs(int(time.time()) - int(timestamp)) > 300:
        return False
    expected = (
        "sha256="
        + hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    )
    return hmac.compare_digest(headers["X-Jackil-Signature"], expected)
```

## Project layout

```
apps/
├── accounts/       User (roles), Department, profile
├── tickets/        Ticket, TicketMessage, Attachment, TicketRating, SavedView, domain signals (events.py)
├── inbox/          Inbox (SMTP/IMAP), outbound email, inbound ingest
├── sla/            SLA targets, business schedule, engine, check_sla
├── automation/     Macros + automation rules engine
├── kb/             Knowledge base / Help Center
├── projects/       Projects, issues, boards, backlogs, sprints
├── wiki/           Spaces, pages, revisions, templates, attachments
├── links/          Dynamic Links: the link registry and the link picker
├── items/          Dynamic Items: kinds, fields and records
├── dashboards/     Dashboards and their widgets
├── reports/        Saved reports and CSV export
├── portals/        Customer portals per department
├── vigil/          The Vigil connection: client, search, widgets, status embeds
├── licensing/      Edition: verifies the SQSY Business licence from Vigil
├── saml/           SAML single sign-on (SQSY Business)
├── civilsso/       Civil SSO
├── api/            REST API (DRF), API keys, webhooks
├── customfields/   Custom fields + request forms
├── notifications/  In-app notifications
└── console/        Admin settings console + branding
```

Under `docs/`: `code-map.md` says where to start reading the code,
`architecture.md` how it fits together, and `wiki.html` is the user guide.

## Two-factor code from Civil

`apps/mfa` came from Civil and has changes of its own. This tells you when Civil's
changed since they were last compared, so that no fix is missed:

```bash
CIVIL_MFA_PATH=../Civil/apps/mfa python scripts/check_mfa_sync.py
```

Take over what Jackil needs, then run it again with `--accept`. To have CI do it,
set the repository variable `CHECK_CIVIL_MFA` to `true`.

## License

AGPLv3 — see [LICENSE](LICENSE). SQSY Business features are unlocked by an
SQSY Business licence on the Vigil instance Jackil is linked to.
