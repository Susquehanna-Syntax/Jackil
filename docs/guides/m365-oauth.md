# Connect a Microsoft 365 mailbox

Microsoft 365 no longer accepts a password over IMAP. Jackil signs in with
OAuth instead, through an app you register in your own Entra ID tenant. You do
this once; after that, each inbox is connected with a button.

You need an account that may register apps, and shell access to the server
Jackil runs on.

## 1. Register the app

1. Open the [Entra admin center](https://entra.microsoft.com), then **App
   registrations**, **New registration**.
2. Name it, for example `Jackil`.
3. Under **Supported account types**, choose accounts in this organizational
   directory only.
4. Under **Redirect URI**, choose **Web** and enter your Jackil address
   followed by `/inbox/oauth/callback/`, with the last slash:

       https://help.example.com/inbox/oauth/callback/

5. Register it. Note the **Application (client) ID** and the **Directory
   (tenant) ID**.

## 2. Add the permissions

Under **API permissions**, add these as **delegated** permissions:

| API | Permission | Used for |
|---|---|---|
| Office 365 Exchange Online | `IMAP.AccessAsUser.All` | Reading the mailbox |
| Microsoft Graph | `Mail.Send` | Sending replies |
| Microsoft Graph | `Mail.Send.Shared` | Sending from a shared mailbox |
| Microsoft Graph | `offline_access`, `openid`, `profile`, `email` | Staying connected, and showing which account is |

Exchange Online is under **APIs my organization uses**. If your tenant does not
let people consent to apps themselves, choose **Grant admin consent**.

## 3. Create a secret

Under **Certificates & secrets**, create a client secret and copy its **Value**
(not the Secret ID) at once; it is shown only one time. Secrets expire: put the
date in your calendar. When it passes, mail stops until you set a new one.

## 4. Configure Jackil

Add this to `.env`, then restart with `docker compose up -d`:

    OAUTH_MICROSOFT_CLIENT_ID=<Application (client) ID>
    OAUTH_MICROSOFT_CLIENT_SECRET=<secret value>
    OAUTH_MICROSOFT_TENANT=<Directory (tenant) ID>
    OAUTH_REDIRECT_BASE=https://help.example.com

`OAUTH_REDIRECT_BASE` is the address from step 1 without the path. Microsoft
accepts only `https://` there, except for `http://localhost`.

## 5. Connect the inbox

1. Check that IMAP is on for the mailbox: Microsoft 365 admin center, **Users**,
   the user, **Mail**, **Manage email apps**.
2. In Jackil, open **Settings**, **Email** at the address from step 4. Create
   the inbox with the mailbox's address, and save it.
3. Open it again and choose **Connect Microsoft 365**, then sign in with the
   account that owns the mailbox.

The SMTP and IMAP servers and passwords of the inbox are not used while it is
connected.

### Shared mailboxes

A shared mailbox has no sign-in of its own. Give the inbox the shared mailbox's
address, and connect it with a normal account that has both **Full Access** and
**Send As** on the shared mailbox.

## Disconnecting

**Disconnect** makes Jackil forget its tokens. To withdraw the permission at
Microsoft too, remove the app from the account at
<https://myapps.microsoft.com>, or delete the app registration.

## When it does not work

| You see | Meaning |
|---|---|
| "Open Jackil at … to connect a mailbox" | You opened Jackil at another address than `OAUTH_REDIRECT_BASE`. |
| Microsoft says the redirect URI does not match | Step 1.4 and `OAUTH_REDIRECT_BASE` differ, or the last slash is missing. |
| `invalid_client` | The secret is wrong or has expired. |
| `access_denied` | Consent was declined, or an administrator has to grant it (step 2). |
| `invalid_grant` in the inbox's last poll status | The sign-in was withdrawn, or the password changed. Connect again. |
| `AUTHENTICATE failed` in the last poll status | IMAP is off for the mailbox, or the account has no Full Access to it. |
