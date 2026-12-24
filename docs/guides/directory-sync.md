# Accounts from Entra ID or LDAP

`manage.py sync_directory` reads the people of a directory and creates or
updates their accounts in one organization. It only reads the directory. Look
at what it would do first:

```bash
docker compose exec web python manage.py sync_directory --source entra --dry-run
```

Leave out `--dry-run` to save it. To run it on a schedule, set
`DIRECTORY_SYNC_SOURCE` to `entra` or `ldap` and `DIRECTORY_SYNC_EVERY_MINUTES`,
and restart the `scheduler` service.

## What it does

- Everybody with an email address whose account is on gets an account. Somebody
  who already has one with that address keeps it, with its password.
- Name and department follow the directory. What is empty there stays as it is
  here. The address follows only for accounts the sync created; for others a
  change is listed as an error, to be made by hand.
- Members of the agent group become agents, members of the admin group admins.
  Without an agent group, nobody is made a customer again.
- **Admins stay admins.** Take the role away in Jackil. Agents who had an
  account before the first sync stay agents too.
- New accounts have no password, and nobody is emailed. See below for how
  people sign in.
- An account of another organization is never touched; it is listed as an error.

### People who left

With `--deactivate-missing`, or `DIRECTORY_SYNC_DEACTIVATE_MISSING=1`, accounts
that the directory no longer lists are switched off. This is only for accounts
the sync created, never for the last admin. If they come back, so does the
account. When more than half would go at once, nothing is changed, because that
is more often a wrong filter than a mass exit; `--allow-many` does it anyway.

## Signing in

Single sign-on does not go by email address on its own, so without a setting a
synced person's first SAML sign-in would make a second account. Turn on **Sign
people in to the account the directory sync made for them** under Settings,
SSO. With "Allow new users" off as well, only people from the directory get in.

People are matched by their id in the directory, never by address. Entra ID
sends it by itself. With LDAP, set **Directory id attribute** to an attribute in
which your identity provider sends the `objectGUID` (as text, like
`6f9619ff-8b86-d011-b42d-00c04fc964ff`) or the `entryUUID`. It never opens an
account that has a password, that was here before the sync, or that somebody has
signed in to with SAML. Civil sign-in does not have
this setting.

## Entra ID

1. In the Entra admin center, register an app. It needs no redirect address.
2. Under API permissions, add the Microsoft Graph **application** permissions
   `User.Read.All` and `GroupMember.Read.All`, and grant admin consent.
3. Create a client secret and note when it expires.
4. Set `ENTRA_TENANT_ID`, `ENTRA_CLIENT_ID` and `ENTRA_CLIENT_SECRET` in `.env`,
   and `ENTRA_AGENT_GROUP_ID` and `ENTRA_ADMIN_GROUP_ID` to the object IDs of
   your groups. Groups inside those groups count.

## Active Directory and LDAP

```
LDAP_URL=ldaps://dc.example.com
LDAP_BIND_DN=CN=jackil,OU=Service,DC=example,DC=com
LDAP_BIND_PASSWORD=...
LDAP_BASE_DN=OU=People,DC=example,DC=com
LDAP_AGENT_GROUP_DN=CN=Helpdesk,OU=Groups,DC=example,DC=com
LDAP_ADMIN_GROUP_DN=CN=Helpdesk Admins,OU=Groups,DC=example,DC=com
```

- Use an account that can only read.
- The connection has to be encrypted: `ldaps://`, or `ldap://` with
  `LDAP_STARTTLS=1`. The certificate must be valid for the host name in the
  URL. If your own CA signed it, put the CA's certificate in the data volume and
  its path in `LDAP_CA_CERT`. `LDAP_ALLOW_PLAINTEXT=1` sends the password
  unencrypted; only use it for a test.
- People are recognized by `objectGUID` or `entryUUID`, which the account has to
  be allowed to read.
- `LDAP_USER_FILTER` picks the people; the default is
  `(&(objectClass=person)(mail=*))`. Accounts that Active Directory has disabled
  are always left out.
- Members of a group directly inside the agent or admin group count as well, if
  the server lists people's groups (`memberOf`), as Active Directory does.
