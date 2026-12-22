# Connect a Gmail or Google Workspace mailbox

Google does not let programs sign in to a mailbox with its normal password.
Jackil signs in with OAuth instead, through an app you register at Google. You
do this once; after that, each inbox is connected with a button.

You need an account that may use the Google Cloud console, and shell access to
the server Jackil runs on.

## 1. Register the app

1. Open the [Google Cloud console](https://console.cloud.google.com) and create
   a project, for example `Jackil`.
2. Open **Google Auth Platform** and fill in the name and contact addresses.
3. Under **Audience**, choose:
   - **Internal** if your mailboxes are in your own Google Workspace. This is
     the simplest: Google asks for no review.
   - **External** for a mailbox at gmail.com. Then also press **Publish app**.
     While the app is in testing, Google ends every connection after 7 days.
4. Under **Data access**, add the scope `https://mail.google.com/`.
5. Under **Clients**, create a client of the type **Web application**. Under
   **Authorized redirect URIs**, enter your Jackil address followed by
   `/inbox/oauth/callback/`, with the last slash:

       https://help.example.com/inbox/oauth/callback/

6. Copy the client ID and the client secret.

With **External**, Google shows a warning that it has not checked the app. For
an app that only you use, choose **Advanced** and continue.

Google has one permission for reading and sending mail together. That is why it
says that Jackil gets full access to Gmail.

## 2. Configure Jackil

Add this to `.env`, then restart with `docker compose up -d`:

    OAUTH_GOOGLE_CLIENT_ID=<client ID>
    OAUTH_GOOGLE_CLIENT_SECRET=<client secret>
    OAUTH_REDIRECT_BASE=https://help.example.com

`OAUTH_REDIRECT_BASE` is the address from step 1 without the path.

## 3. Connect the inbox

1. In Jackil, open **Settings**, **Email** at that address. Create the inbox
   with the mailbox's address, and save it.
2. Open it again and choose **Connect Gmail**, then sign in with that same
   account. Jackil refuses another account, so nobody's own mail becomes tickets
   by mistake.

The SMTP and IMAP servers and passwords of the inbox are not used while it is
connected.

If customers write to an alias or a group, put the account behind it in **IMAP
username**, and sign in with that account. For replies to come from the alias,
add it in Gmail under **Settings**, **Accounts**, **Send mail as**.

## Disconnecting

**Disconnect** makes Jackil forget its tokens. To withdraw the permission at
Google too, remove the app at <https://myaccount.google.com/connections>.

## When it does not work

| You see | Meaning |
|---|---|
| "Open Jackil at … to connect a mailbox" | You opened Jackil at another address than `OAUTH_REDIRECT_BASE`. |
| Google says `redirect_uri_mismatch` | Step 1.5 and `OAUTH_REDIRECT_BASE` differ, or the last slash is missing. |
| "that was another account than …" | You signed in with an account other than the inbox's. |
| `invalid_client` | The client ID or secret is wrong. |
| `access_denied` | The sign-in was declined, or your Workspace does not allow the app. |
| `invalid_grant` in the inbox's last poll status | The sign-in was withdrawn, the password changed, or the app is still in testing. Connect again. |
