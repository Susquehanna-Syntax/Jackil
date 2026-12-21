"""Settings read from the environment under their ``JACKIL_`` names.

The names they had before 2027.1 still work. Settings that never had another
name are read with ``decouple.config`` directly.
"""

import logging

from decouple import config

logger = logging.getLogger(__name__)

RENAMED = {
    "DEBUG": "JACKIL_DEBUG",
    "SECRET_KEY": "JACKIL_SECRET_KEY",
    "ALLOWED_HOSTS": "JACKIL_ALLOWED_HOSTS",
    "TRUST_X_FORWARDED_PROTO": "JACKIL_TRUST_PROXY",
    "DB_HOST": "JACKIL_DB_HOST",
    "DB_NAME": "JACKIL_DB_NAME",
    "DB_USER": "JACKIL_DB_USER",
    "DB_PASSWORD": "JACKIL_DB_PASSWORD",
    "DB_PORT": "JACKIL_DB_PORT",
}
_OLD_NAMES = {new: old for old, new in RENAMED.items()}


def env(name, default, cast=str):
    """The setting *name*, else its old name, else *default*.

    An empty value counts as not set: a new ``JACKIL_SECRET_KEY=`` line copied
    from the example must not hide the key an older ``.env`` still holds.
    """
    for candidate in (name, _OLD_NAMES[name]):
        if config(candidate, default=""):
            return config(candidate, cast=cast)
    return default


def warn_about_old_names():
    """One line that lists every old name in use, and what to call it now."""
    used = [
        f"{old} is now {new}"
        for old, new in RENAMED.items()
        if config(old, default="") and not config(new, default="")
    ]
    if used:
        logger.warning(
            "Old setting names still work but will be removed in a later release: %s.",
            ", ".join(used),
        )
