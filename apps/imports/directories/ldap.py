"""Accounts from Active Directory or another LDAP server.

The connection is read-only and encrypted, and the server's certificate is
checked. Its credentials come from the environment only.
"""

import logging
import ssl
import uuid

import ldap3
from decouple import config
from ldap3.core.exceptions import LDAPException
from ldap3.utils.dn import parse_dn

from . import DirectoryError, Person, role_for

logger = logging.getLogger("jackil.directory")

TIMEOUT = 30
PAGE = 500
#: userAccountControl of Active Directory: the account is switched off.
DISABLED = 0x2
HINTS = {
    "LDAPSocketOpenError": "no connection; check the address and the server's certificate",
    "LDAPStartTLSError": "the server refused STARTTLS",
    "LDAPInvalidCredentialsResult": "LDAP_BIND_DN or LDAP_BIND_PASSWORD is wrong",
    "LDAPNoSuchObjectResult": "LDAP_BASE_DN or a group does not exist",
}
# Active Directory has an objectGUID, OpenLDAP and others an entryUUID.
FIELDS = "mail givenName sn department memberOf userAccountControl objectGUID entryUUID".split()


def _on(name):
    return config(name, default="0").strip().lower() in ("1", "true", "yes", "on")


def _same(dn):
    """*dn* in one spelling, for comparing."""
    try:
        return tuple((key.lower(), value.casefold()) for key, value, _ in parse_dn(dn, strip=True))
    except LDAPException:
        raise DirectoryError(f"{dn} is not a distinguished name.") from None


def _texts(entry, name):
    """The values of an attribute. Servers differ in how they spell its name."""
    found = {key.lower(): values for key, values in entry["raw_attributes"].items()}
    return [value.decode("utf-8", "replace") for value in found.get(name.lower(), [])]


def _text(entry, name):
    return (_texts(entry, name) or [""])[0].strip()


def _id(entry):
    guid = {k.lower(): v for k, v in entry["raw_attributes"].items()}.get("objectguid")
    if guid:
        return str(uuid.UUID(bytes_le=guid[0]))
    if found := _text(entry, "entryUUID"):
        return found
    # Not the DN: the next person with the same name would get this account.
    raise DirectoryError(
        f"{entry['dn']} has no objectGUID or entryUUID that LDAP_BIND_DN may read."
    )


class Client:
    def __init__(self):
        names = ("LDAP_URL", "LDAP_BIND_DN", "LDAP_BIND_PASSWORD", "LDAP_BASE_DN")
        self.url, self.user, self.password, self.base = (config(n, default="") for n in names)
        if not (self.url and self.user and self.password and self.base):
            raise DirectoryError(f"Set {', '.join(names)}.")
        scheme = self.url.partition("://")[0].lower()
        if scheme not in ("ldap", "ldaps"):
            raise DirectoryError("LDAP_URL starts with ldaps:// or ldap://.")
        self.start_tls = scheme == "ldap" and _on("LDAP_STARTTLS")
        if scheme == "ldap" and not self.start_tls:
            if not _on("LDAP_ALLOW_PLAINTEXT"):
                raise DirectoryError(
                    "LDAP_URL is not encrypted. Use ldaps://, or set LDAP_STARTTLS=1."
                )
            logger.warning("LDAP is read without encryption (LDAP_ALLOW_PLAINTEXT).")

    def list_users(self):
        try:
            with self._connect() as connection:
                agents = self._members(connection, "LDAP_AGENT_GROUP_DN")
                admins = self._members(connection, "LDAP_ADMIN_GROUP_DN")
                wanted = config("LDAP_USER_FILTER", default="(&(objectClass=person)(mail=*))")
                rows = self._search(connection, self.base, wanted, ldap3.SUBTREE, FIELDS)
                return [self._person(row, agents, admins) for row in rows if self._usable(row)]
        except LDAPException as exc:
            # Its text can hold the DN it signed in with.
            name = type(exc).__name__
            raise DirectoryError(f"LDAP could not be read: {HINTS.get(name, name)}.") from None

    def _connect(self):
        # ldap3 checks no certificate unless it is told to.
        tls = ldap3.Tls(
            validate=ssl.CERT_REQUIRED, ca_certs_file=config("LDAP_CA_CERT", default="") or None
        )
        server = ldap3.Server(self.url, tls=tls, get_info=ldap3.NONE, connect_timeout=TIMEOUT)
        return ldap3.Connection(
            server,
            self.user,
            self.password,
            auto_bind=ldap3.AUTO_BIND_TLS_BEFORE_BIND if self.start_tls else ldap3.AUTO_BIND_NO_TLS,
            read_only=True,
            raise_exceptions=True,
            receive_timeout=TIMEOUT,
            # A referral would take the password to whatever server it names.
            auto_referrals=False,
            check_names=False,
        )

    def _search(self, connection, base, wanted, scope, fields):
        rows = connection.extend.standard.paged_search(
            base, wanted, search_scope=scope, attributes=fields, paged_size=PAGE, generator=False
        )
        return [row for row in rows if row["type"] == "searchResEntry"]

    def _members(self, connection, setting):
        """The group named in *setting*, and the direct members it lists."""
        dn = config(setting, default="")
        if not dn:
            return set()
        fields = ["member", "uniqueMember"]
        found = self._search(connection, dn, "(objectClass=*)", ldap3.BASE, fields)
        if not found:
            raise DirectoryError(f"The group in {setting} was not found.")
        members = _texts(found[0], "member") + _texts(found[0], "uniqueMember")
        return {_same(dn), *map(_same, members)}

    def _usable(self, row):
        flags = _text(row, "userAccountControl")
        off = flags.lstrip("-").isdecimal() and int(flags) & DISABLED
        return bool(_text(row, "mail")) and not off

    def _person(self, row, agents, admins):
        # Active Directory lists the groups on the person, and only the first
        # 1,500 members on a group; other servers have just the group's list.
        me = {_same(row["dn"]), *map(_same, _texts(row, "memberOf"))}
        return Person(
            id=_id(row),
            email=_text(row, "mail"),
            first_name=_text(row, "givenName"),
            last_name=_text(row, "sn"),
            department=_text(row, "department"),
            role=role_for(
                is_admin=bool(me & admins), is_agent=bool(me & agents), agents_known=bool(agents)
            ),
        )
