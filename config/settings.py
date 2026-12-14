import os
from pathlib import Path

from decouple import config

from apps.licensing.keys import trusted_public_key

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = config("SECRET_KEY", default="django-insecure-dev-key-change-in-production")
DEBUG = config("DEBUG", default=True, cast=bool)
ALLOWED_HOSTS = config("ALLOWED_HOSTS", default="localhost,127.0.0.1").split(",")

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
if config("TRUST_X_FORWARDED_PROTO", default=False, cast=bool):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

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
            "NAME": config("DB_NAME", default="jackil"),
            "USER": config("DB_USER", default="jackil"),
            "PASSWORD": config("DB_PASSWORD", default="jackil123"),
            "HOST": config("DB_HOST", default="db"),
            "PORT": config("DB_PORT", default="5432"),
        }
    }

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

JACKIL_LICENSE_PUBLIC_KEY = trusted_public_key(BASE_DIR, debug=DEBUG, environ=os.environ)

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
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
    "apps.notifications",
    "apps.dashboards",
    "apps.links",
    "apps.items",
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
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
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
                "apps.civilsso.context_processors.civil",
                "apps.saml.context_processors.saml",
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
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]

STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

# Max upload size for ticket attachments (default 25 MB).
MAX_ATTACHMENT_SIZE = config("MAX_ATTACHMENT_SIZE", default=25 * 1024 * 1024, cast=int)

AUTH_USER_MODEL = "accounts.User"

LOGIN_URL = "accounts:login"
# Self-service sign-up at /accounts/register/. Off by default: staff create
# accounts, and email requesters get theirs when their first mail arrives.
ALLOW_REGISTRATION = config("ALLOW_REGISTRATION", default=False, cast=bool)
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

# Public base URL used when building links in outbound email.
SITE_URL = config("SITE_URL", default="http://localhost:8000")

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "apps.api.auth.ApiKeyAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_PAGINATION_CLASS": "apps.api.pagination.StandardPagination",
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.UserRateThrottle",
        "rest_framework.throttling.AnonRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "user": "1000/hour",
        "anon": "100/hour",
    },
}

MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"


# Civil SSO (opt-in shared identity for the SQSY family). Unset = off.
CIVIL_URL = os.environ.get("CIVIL_URL", "")
CIVIL_APP_SLUG = os.environ.get("CIVIL_APP_SLUG", "jackil")

# Two-factor sign-in (apps.mfa, copied from Civil). Staff only; see
# apps/accounts/mfa_policy.py. Keys need the address people open Jackil at.
MFA_ISSUER = "Jackil"
MFA_RP_NAME = "Jackil"
MFA_PUBLIC_URL = config("MFA_PUBLIC_URL", default="")
MFA_REQUIRED = "apps.accounts.mfa_policy.required"
MFA_LOGIN_TEMPLATE = "accounts/login.html"

# ─── Backups (apps.backups, manage.py backup) ─────────────────────────────
# Timestamped archives live in BACKUP_DIR — deliberately not MEDIA_ROOT or
# STATIC_ROOT, so collectstatic and uploads never mix with restore points.
BACKUP_DIR = Path(config("BACKUP_DIR", default=str(BASE_DIR / "backups")))
BACKUP_RETENTION_DAYS = 14
# Empty bucket = no off-site copy. Credentials: standard AWS environment
# (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY / AWS_REGION or a profile).
BACKUP_S3_BUCKET = config("BACKUP_S3_BUCKET", default="")
BACKUP_S3_PREFIX = config("BACKUP_S3_PREFIX", default="")
# Release version, stamped into every backup manifest.
APP_VERSION = config("APP_VERSION", default="2027.1.0")
