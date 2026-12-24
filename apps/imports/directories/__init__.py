"""Where accounts can come from: one module for each kind of directory.

Each has a ``Client`` with ``list_users()``, which returns every account of the
directory that may be used, or raises DirectoryError. Never part of them: who
is missing is taken for gone.
"""

from dataclasses import dataclass


class DirectoryError(Exception):
    """The directory was not read. The message holds no credentials."""


@dataclass(frozen=True)
class Person:
    #: What the directory never changes about them.
    id: str
    email: str
    first_name: str = ""
    last_name: str = ""
    department: str = ""
    role: str | None = None


def role_for(*, is_admin, is_agent, agents_known):
    """None, for as it is here, unless the settings name a group to go by."""
    if is_admin:
        return "admin"
    if is_agent:
        return "agent"
    return "customer" if agents_known else None


def client_for(source):
    # Imported here: ldap3 is only needed by those who use it.
    if source == "entra":
        from .entra import Client
    elif source == "ldap":
        from .ldap import Client
    else:
        raise DirectoryError(f"There is no directory called {source}.")
    return Client()
