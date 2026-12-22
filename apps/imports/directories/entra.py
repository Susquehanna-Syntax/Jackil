"""Accounts from Microsoft Entra ID, over Graph.

The app registration needs the application permissions ``User.Read.All`` and
``GroupMember.Read.All``. Its credentials come from the environment only.
"""

import json
import time
import urllib.error
import urllib.request
from urllib.parse import quote, urlencode, urlsplit

from decouple import config

from apps.api.outbound import open_url
from apps.inbox.oauth import MICROSOFT, OAuthError, post_token

from . import DirectoryError, Person, role_for

GRAPH = "https://graph.microsoft.com/v1.0"
TIMEOUT = 30
#: Graph asks to wait when it is busy.
ATTEMPTS = 4
LONGEST_WAIT = 30


class Client:
    def __init__(self):
        names = ("ENTRA_TENANT_ID", "ENTRA_CLIENT_ID", "ENTRA_CLIENT_SECRET")
        self.tenant, self.client_id, self.secret = (config(name, default="") for name in names)
        if not (self.tenant and self.client_id and self.secret):
            raise DirectoryError(f"Set {', '.join(names)}.")
        self.agents_group = config("ENTRA_AGENT_GROUP_ID", default="")
        self.admins_group = config("ENTRA_ADMIN_GROUP_ID", default="")
        self.token = ""

    def list_users(self):
        self.token = self._sign_in()
        agents = self._members(self.agents_group)
        admins = self._members(self.admins_group)
        fields = "id,mail,givenName,surname,department"
        query = {"$filter": "accountEnabled eq true", "$select": fields, "$top": 999}
        return [
            Person(
                id=row["id"],
                email=row["mail"],
                first_name=row.get("givenName") or "",
                last_name=row.get("surname") or "",
                department=row.get("department") or "",
                role=role_for(
                    is_admin=row["id"] in admins,
                    is_agent=row["id"] in agents,
                    agents_known=bool(self.agents_group),
                ),
            )
            for row in self._rows("users", query)
            if row.get("mail")
        ]

    def _sign_in(self):
        fields = {
            "grant_type": "client_credentials",
            "client_id": self.client_id,
            "client_secret": self.secret,
            "scope": "https://graph.microsoft.com/.default",
        }
        try:
            _, answer = post_token(
                MICROSOFT.token_address.format(tenant=quote(self.tenant, "")), fields
            )
        except OAuthError as exc:
            raise DirectoryError(f"Microsoft sign-in failed: {exc.code}") from None
        if not answer.get("access_token"):
            raise DirectoryError(f"Microsoft sign-in failed: {answer.get('error', 'no token')}")
        return answer["access_token"]

    def _members(self, group):
        """Ids of everybody in the group, and in the groups inside it."""
        if not group:
            return set()
        path = f"groups/{quote(group, '')}/transitiveMembers"
        return {row["id"] for row in self._rows(path, {"$select": "id", "$top": 999})}

    def _rows(self, path, query):
        url = f"{GRAPH}/{path}?{urlencode(query, quote_via=quote)}"
        while url:
            # The token goes along, so only to Graph.
            if urlsplit(url)[:2] != urlsplit(GRAPH)[:2]:
                raise DirectoryError("Graph pointed to another site for its next page.")
            page = self._get(url)
            if "value" not in page:
                raise DirectoryError("Graph sent an answer without a list.")
            yield from page["value"]
            url = page.get("@odata.nextLink")

    def _get(self, url):
        request = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"})
        for attempt in range(1, ATTEMPTS + 1):
            try:
                with open_url(request, TIMEOUT, allow_private=True) as response:
                    return json.loads(response.read())
            except urllib.error.HTTPError as exc:
                if exc.code not in (429, 503, 504) or attempt == ATTEMPTS:
                    path = urlsplit(url).path
                    raise DirectoryError(f"Graph answered {exc.code} for {path}.") from None
                wait = exc.headers.get("Retry-After", "")
                time.sleep(min(int(wait), LONGEST_WAIT) if wait.isdecimal() else 2**attempt)
            except (OSError, ValueError) as exc:
                raise DirectoryError(f"Graph could not be read: {type(exc).__name__}.") from None
