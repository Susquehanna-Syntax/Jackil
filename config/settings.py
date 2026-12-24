import os
import re
from pathlib import Path

from decouple import config
from django.core.exceptions import ImproperlyConfigured

from apps.licensing.keys import trusted_public_key
from config.env import env, warn_about_old_names
from config.secrets import load_secret_key

BASE_DIR = Path(__file__).resolve().parent.parent

# Writable state that must survive container restarts; the Docker image puts
# it on the /app/data volume. The secrets encryption key (config/crypto.py)
# and SECRET_KEY are generated here on first boot — keep it out of database-only backups.
DATA_DIR = Path(config("JACKIL_DATA_DIR", default=str(BASE_DIR / "data")))

DEBUG = env("JACKIL_DEBUG", False, bool)
SECRET_KEY = load_secret_key(env("JACKIL_SECRET_KEY", ""), debug=DEBUG, data_dir=DATA_DIR)
# Earlier keys, comma-separated: still accepted, never used for anything new.
SECRET_KEY_FALLBACKS = [
    key.strip()
    for key in config("JACKIL_SECRET_KEY_FALLBACKS", default="").split(",")
    if key.strip()
]
warn_about_old_names()
ALLOWED_HOSTS = env("JACKIL_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

# Origins trusted for unsafe (POST) requests. Required when the app is reached
# through a reverse proxy or an external hostname, otherwise Django rejects the
# login/POST with "Origin checking failed". Comma-separated, scheme included,
# e.g. CSRF_TRUSTED_ORIGINS=https://jackil-tail.kingdom.local,https://help.acme.com
CSRF_TRUSTED_ORIGINS = [
    o.strip() for o in config("CSRF_TRUSTED_ORIGINS", default="").split(",") if o.strip()
]

# Behind a reverse proxy that terminates TLS, Django sees plain http unless it
# trusts the proxy's X-Forwarded-Proto. SAML builds its own addresses from the
# request, so it needs this to advertise https. Opt in only when the proxy
# always sets (overwrites) that header: a client could forge it otherwise.
# Sign-in throttling counts guesses per client address. Behind a proxy every
# request comes from the proxy, so set this when the proxy appends the
# client's address to X-Forwarded-For (most do).
TRUST_X_FORWARDED_FOR = config("TRUST_X_FORWARDED_FOR", default=False, cast=bool)
TRUST_PROXY = env("JACKIL_TRUST_PROXY", False, bool)
BEHIND_A_PROXY = TRUST_X_FORWARDED_FOR or TRUST_PROXY

if TRUST_PROXY:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")


def secure_cookies_default(debug: bool) -> bool:
    return not debug


# Secure cookies ride HTTPS only; dev (DEBUG) needs plain http to keep
# working. SECURE_COOKIES=0 is for a server people reach over plain http.
SESSION_COOKIE_SECURE = config("SECURE_COOKIES", default=secure_cookies_default(DEBUG), cast=bool)
CSRF_COOKIE_SECURE = config("SECURE_COOKIES", default=secure_cookies_default(DEBUG), cast=bool)

# HSTS is opt-in: seconds=0 keeps it off until the site is known-good on
# https, so a misconfigured host cannot pin itself out of reach.
SECURE_HSTS_SECONDS = config("HSTS_SECONDS", default=0, cast=int)
SECURE_HSTS_INCLUDE_SUBDOMAINS = config("HSTS_INCLUDE_SUBDOMAINS", default=False, cast=bool)

# Content-Security-Policy (config/csp.py). CSP_ENABLED=0 turns it off.
CSP_ENABLED = config("CSP_ENABLED", default=True, cast=bool)

# Database — Postgres in production, SQLite for zero-dependency local dev.
# Set USE_SQLITE=1 in your .env to develop without a Postgres server.
USE_SQLITE = config("USE_SQLITE", default=False, cast=bool)

if USE_SQLITE:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": env("JACKIL_DB_NAME", "jackil"),
            "USER": env("JACKIL_DB_USER", "jackil"),
            "PASSWORD": env("JACKIL_DB_PASSWORD", "jackil123"),
            "HOST": env("JACKIL_DB_HOST", "db"),
            "PORT": env("JACKIL_DB_PORT", "5432"),
            # Reuse connections across requests; SQLite ignores this and
            # stays at 0.
            "CONN_MAX_AGE": config("DB_CONN_MAX_AGE", default=60, cast=int),
        }
    }

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# The Vigil outage flag (apps.vigil.client.DOWN_KEY) and the link picker's
# search results have to be shared by every worker: with the default local-
# memory cache each process pings a dead Vigil on its own, and one worker's
# "don't ask again" tells the others nothing.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "jackil_cache",
    }
}

JACKIL_LICENSE_PUBLIC_KEY = trusted_public_key(BASE_DIR, debug=DEBUG, environ=os.environ)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    "apps.tenancy",
    "apps.accounts",
    "apps.civilsso",
    "apps.saml",
    "apps.tickets",
    "apps.inbox",
    "apps.console",
    "apps.sla",
    "apps.kb",
    "apps.automation",
    "apps.api",
    "apps.reports",
    "apps.customfields",
    "apps.timetracking",
    "apps.crm",
    "apps.notifications",
    "apps.dashboards",
    "apps.links",
    "apps.items",
    "apps.imports",
    "apps.wiki",
    "apps.projects",
    "apps.vigil",
    "apps.portals",
    "apps.licensing",
    "apps.mfa",
    "apps.backups",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "apps.tenancy.middleware.OrganizationAddressMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.tenancy.middleware.CurrentOrganizationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "config.csp.ContentSecurityPolicyMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.notifications.context_processors.notifications",
                "config.context_processors.features",
                "config.context_processors.business",
                "config.context_processors.client",
                "apps.civilsso.context_processors.civil",
                "apps.saml.context_processors.saml",
                "config.context_processors.csp",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
# Deployment time zone. SLA business schedules default to this zone; each
# schedule can then name the IANA zone its workday window belongs to. Overridable
# so an existing deployment's seeded schedule picks up its real region, but the
# stored field is authoritative from then on — change TIME_ZONE and existing
# schedules keep their own zone.
TIME_ZONE = config("JACKIL_TIME_ZONE", default="UTC")
USE_I18N = True
USE_TZ = True

# Absolute: a relative one would follow the /o/<slug>/ of the page being served.
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# Max upload size for ticket attachments (default 25 MB).
MAX_ATTACHMENT_SIZE = config("MAX_ATTACHMENT_SIZE", default=25 * 1024 * 1024, cast=int)
# Total size of files attached to one outgoing email (default 20 MB).
OUTBOUND_ATTACHMENT_BUDGET = config(
    "OUTBOUND_ATTACHMENT_BUDGET", default=20 * 1024 * 1024, cast=int
)

AUTH_USER_MODEL = "accounts.User"

LOGIN_URL = "accounts:login"
# Self-service sign-up at /accounts/register/. Off by default: staff create
# accounts, and email requesters get theirs when their first mail arrives.
ALLOW_REGISTRATION = config("ALLOW_REGISTRATION", default=False, cast=bool)

# Email customers when their ticket is resolved or closed (issue #45). Turn
# off where status is considered internal; replies are always emailed.
NOTIFY_STATUS_EMAILS = config("NOTIFY_STATUS_EMAILS", default=True, cast=bool)
# A customer whose ticket was merged sees which ticket it went on in, if that
# one is theirs too.
SHOW_MERGED_LINK_TO_CUSTOMERS = config("SHOW_MERGED_LINK_TO_CUSTOMERS", default=False, cast=bool)
LOGIN_REDIRECT_URL = "tickets:dashboard"
LOGOUT_REDIRECT_URL = "accounts:login"

# ─── Email ────────────────────────────────────────────────────────────────
# Dev uses the console backend (messages print to stdout) so the full
# email↔ticket pipeline is testable without a live mailbox. In production set
# EMAIL_BACKEND to SMTP and configure the inbox under Settings ▸ Email, which
# stores per-inbox SMTP/IMAP credentials in the database (see apps.inbox).
EMAIL_BACKEND = config("EMAIL_BACKEND", default="django.core.mail.backends.console.EmailBackend")
EMAIL_HOST = config("EMAIL_HOST", default="localhost")
EMAIL_PORT = config("EMAIL_PORT", default=25, cast=int)
EMAIL_HOST_USER = config("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = config("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = config("EMAIL_USE_TLS", default=False, cast=bool)
DEFAULT_FROM_EMAIL = config("DEFAULT_FROM_EMAIL", default="support@jackil.local")

# Inbound mail poll_inbox cannot import is retried on this many polls, then
# moved to the IMAP folder below (created if missing; "/" is replaced by the
# server's hierarchy separator) and admins are notified.
MAIL_FAILURE_LIMIT = config("MAIL_FAILURE_LIMIT", default=5, cast=int)
MAIL_FAILED_FOLDER = config("MAIL_FAILED_FOLDER", default="Jackil/Failed")
# Off accepts any certificate from an inbox's own IMAP server, a forged one too.
# Microsoft's and Google's are always checked.
IMAP_VERIFY_CERTIFICATES = config("IMAP_VERIFY_CERTIFICATES", default=True, cast=bool)
# A poll holds its inbox for at most this long; a poller that died mid-run
# stops blocking the next one after it.
MAIL_POLL_LOCK_SECONDS = config("MAIL_POLL_LOCK_SECONDS", default=1800, cast=int)

# Public base URL used when building links in outbound email.
# Whether webhooks may reach this machine and the local network. Off, because
# whoever may write a rule could otherwise make the server call its neighbours.
AUTOMATION_WEBHOOK_ALLOW_PRIVATE = config(
    "AUTOMATION_WEBHOOK_ALLOW_PRIVATE", default=False, cast=bool
)
SITE_URL = config("SITE_URL", default="http://localhost:8000")
# What the CRM's amounts are in: an ISO 4217 code. Changing it converts nothing.
CRM_CURRENCY = config("CRM_CURRENCY", default="USD").strip().upper()

# Prefix the default organization's ticket keys (TKT-1042) start out with. Each
# organization has its own, changed in the admin.
TICKET_KEY_PREFIX = config("TICKET_KEY_PREFIX", default="TKT")
if not re.fullmatch(r"[A-Z][A-Z0-9]{1,9}", TICKET_KEY_PREFIX):
    raise ImproperlyConfigured("TICKET_KEY_PREFIX must match ^[A-Z][A-Z0-9]{1,9}$.")

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "apps.api.auth.ApiKeyAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_PAGINATION_CLASS": "apps.api.pagination.StandardPagination",
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.UserRateThrottle",
        "rest_framework.throttling.AnonRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "user": "1000/hour",
        "anon": "100/hour",
    },
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Jackil API",
    "VERSION": "1",
    # The page's scripts from our own static files: the CSP allows no other site.
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "PREPROCESSING_HOOKS": ["apps.api.schema.preprocess_api_endpoints"],
}

MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"

# ─── Logging ──────────────────────────────────────────────────────────────
# One console handler to stdout so the container runtime collects logs.
# Root level comes from LOG_LEVEL (default INFO); django.request stays at
# WARNING so 404s don't flood it, our apps loggers at INFO.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "plain": {
            "format": "{levelname} {asctime} {name} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "stream": "ext://sys.stdout",
            "formatter": "plain",
        },
    },
    "root": {
        "level": config("LOG_LEVEL", default="INFO"),
        "handlers": ["console"],
    },
    "loggers": {
        "django.request": {"handlers": ["console"], "level": "WARNING", "propagate": False},
        # Thirty lines for every PDF.
        "fontTools": {"level": "WARNING"},
        "apps": {
            "handlers": ["console"],
            "level": config("LOG_LEVEL", default="INFO"),
            "propagate": False,
        },
    },
}


# Civil SSO (opt-in shared identity for the SQSY family). Unset = off.
CIVIL_URL = os.environ.get("CIVIL_URL", "")
CIVIL_APP_SLUG = os.environ.get("CIVIL_APP_SLUG", "jackil")
# Turn on once Civil is 2027.1.0 or later (its tokens then carry state).
CIVIL_REQUIRE_TOKEN_STATE = config("CIVIL_REQUIRE_TOKEN_STATE", default=False, cast=bool)
# Refuse Civil sign-in unless Civil's post-quantum key is stored (run
# civil_refresh_key after upgrading Civil). Once the key is stored it is
# enforced regardless of this setting.
CIVIL_REQUIRE_PQ = config("CIVIL_REQUIRE_PQ", default=False, cast=bool)

# Two-factor sign-in (apps.mfa, copied from Civil). Staff only; see
# apps/accounts/mfa_policy.py. Keys need the address people open Jackil at.
MFA_ISSUER = "Jackil"
MFA_RP_NAME = "Jackil"
MFA_PUBLIC_URL = config("MFA_PUBLIC_URL", default="")
MFA_REQUIRED = "apps.accounts.mfa_policy.required"
MFA_LOGIN_TEMPLATE = "accounts/login.html"
# Identity providers whose own MFA we accept in place of ours ("civil", "saml").
# Empty by default: SSO staff sign-ins still need Jackil's second factor.
MFA_TRUSTED_IDPS = tuple(
    p.strip() for p in config("MFA_TRUSTED_IDPS", default="").split(",") if p.strip()
)

# ─── Backups (manage.py backup, manage.py restore_backup) ─────────────────
# In DATA_DIR by default: in Docker that is a volume the app user can write to,
# and unlike MEDIA_ROOT nothing in it is ever served.
BACKUP_DIR = Path(config("BACKUP_DIR", default=str(DATA_DIR / "backups")))
BACKUP_RETENTION_DAYS = config("BACKUP_RETENTION_DAYS", default=14, cast=int)
# Empty bucket = no off-site copy. Credentials: standard AWS environment
# (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_REGION or a profile).
BACKUP_S3_BUCKET = config("BACKUP_S3_BUCKET", default="")
BACKUP_S3_PREFIX = config("BACKUP_S3_PREFIX", default="")
# Release version, stamped into every backup manifest.
APP_VERSION = "2027.1.0"
