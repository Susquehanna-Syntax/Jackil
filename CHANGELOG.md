# Changelog

## 2027.1.0

### Upgrade notes

- **`docker-compose.yml` is now the production setup.** It pulls the published
  image and reads its settings from `.env`. Development moved to
  `docker-compose.dev.yml`. Coming from the old file, before the first start:
  1. `cp .env.example .env` and fill it in.
  2. The database keeps its old password until you change it. Either set
     `POSTGRES_PASSWORD=jackil123` for now, or run
     `docker compose exec db psql -U jackil -c "ALTER USER jackil PASSWORD 'new-password'"`.
  3. Uploads used to live in `./media` in the checkout. Copy them in:
     `docker compose cp ./media/. web:/app/media/`, then run the `chown`
     command below.
- **The image no longer runs as root.** It runs as UID 10001, so a media
  volume from an older version has to change owner once:
  `docker compose run --rm --no-deps -u root --entrypoint chown web -R 10001:10001 /app/media`.
  Until then the container stops at start and prints this command.
- **Sign-in needs https when `DEBUG` is off.** Session and CSRF cookies are
  marked Secure. If people reach Jackil over plain http, set
  `SECURE_COOKIES=0`.

- **Tickets get readable numbers.** `TKT-1042` replaces `#1042` on screen and
  in email subjects. An existing ticket keeps its number (`#42` becomes
  `TKT-42`), links do not change, and replies to old `[#42]` subjects still
  land on the ticket. Set `TICKET_KEY_PREFIX` **before** upgrading if you want
  a prefix other than `TKT`.

- **Mailbox passwords are encrypted** in the database. The key is created in
  `/app/data`, so back up that volume together with the database, or set your
  own key in `JACKIL_ENCRYPTION_KEY`. Without a volume there, the key is derived
  from `SECRET_KEY`, so keep that unchanged.

- **Debug mode is off by default, and a server refuses a weak `JACKIL_SECRET_KEY`**: one
  under 50 characters or starting with `django-insecure-`. **If yours is short,
  set a new one and put the old one in `JACKIL_SECRET_KEY_FALLBACKS`**, or two-factor
  sign-in and stored passwords stop working; everyone signs in again once. New
  installs can leave it empty: Jackil makes one and keeps it in the
  `app_data` volume. Development needs `JACKIL_DEBUG=1`. (#9)

- **Settings have `JACKIL_` names**: `JACKIL_DEBUG`, `JACKIL_SECRET_KEY`,
  `JACKIL_ALLOWED_HOSTS`, `JACKIL_TRUST_PROXY` (was `TRUST_X_FORWARDED_PROTO`)
  and `JACKIL_DB_*`. The old names still work, and Jackil logs which ones to
  rename. A later release removes them. (#17)

- **Ticket tags are lowercase and listed alphabetically**: `VPN` and `vpn` are
  now the same tag. The upgrade converts the tags you have. The API still reads
  and writes them as one comma-separated string. (#15)

- **API keys are stored as hashes.** Existing keys keep working, but the full
  key can no longer be shown again; lists show its first 8 characters. New keys
  start with `jk_`.
- **Sign-in limits wrong guesses**: 5 per account and 20 per address in 15
  minutes, for passwords and second-factor codes. Behind a proxy only the
  per-account limit applies unless you set `TRUST_X_FORWARDED_FOR=1`.

- **Replies by email go through a queue.** They are sent by the scheduler
  within a minute, and retried for about 14 hours if the mail server is down.
  The `scheduler` service does this for you. **If you run the jobs from cron,
  add `python manage.py process_outbox`**, every minute; without it no reply
  leaves Jackil.
- **Customers are emailed when staff resolve or close their ticket**, and
  assignees when a customer answers. Set `NOTIFY_STATUS_EMAILS=0` to keep
  status changes to yourselves. Replies posted through the API are now emailed
  like those on the website, and customers no longer get a copy of their own.

- **Organizations.** Everything you have moves into one organization called
  Default during the upgrade; nothing changes on screen yet. The upgrade
  touches every ticket row once, so on a large install it takes a while.
- Staff can work in several organizations and switch between them from the sidebar.
  They see one organization's tickets at a time; a customer only ever sees their
  own. Add people to an organization in the admin. (#16)
- Each organization has its own settings, ticket numbers, API keys, reports,
  wiki, items and projects. An API key works only in its own organization.
- Customers of an organization open it at `/o/<slug>/`. It can also have its own
  domain: set it in the admin, add it to `JACKIL_ALLOWED_HOSTS` and point its
  DNS at Jackil. Civil and SAML sign-in need that domain registered with the
  identity provider too. Plain addresses keep working. (#16)

- **Webhook deliveries are signed.** Each webhook has a secret, encrypted in the
  database, and the migration gives one to every existing webhook. Receivers
  should check `X-Jackil-Signature` and `X-Jackil-Timestamp` before trusting a
  POST (see the README). The full secret is shown once, when the webhook is
  created or its secret rotated; lists show its last 4 characters.

- **Webhooks no longer follow redirects.** A redirect used to turn the POST into
  a GET without the event. If a webhook's last status is `http 301` or similar,
  enter the address it redirects to.

### Fixed

- **Pinned packages:** the image installs exactly the versions in `requirements-lock.txt` and checks each file's hash. (#17)
- Editing a webhook, a custom field or a request form saves again. The Delete
  button's form ended the page's own form early, so Save did nothing.

### Added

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
