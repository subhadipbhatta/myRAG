# Google Cloud OAuth setup (one-time)

Domain-wide delegation doesn't work for personal `@gmail.com` accounts, so each
of your (up to 5) Drive accounts needs a one-time interactive consent. You only
create **one** OAuth client; each account just authorizes it separately.

## 1. Create the OAuth client (once)

1. Go to [console.cloud.google.com](https://console.cloud.google.com/) and create (or pick) a project.
2. **APIs & Services → Library** → enable the **Google Drive API**.
3. **APIs & Services → OAuth consent screen**:
   - User type: **External**.
   - Fill in app name/support email.
   - Scopes: add `https://www.googleapis.com/auth/drive.readonly`.
   - Test users: add every Gmail address you're going to connect (required while the app is in "Testing" mode — no Google verification review needed for personal use with up to 100 test users).
4. **APIs & Services → Credentials → Create Credentials → OAuth client ID**:
   - Application type: **Desktop app**.
   - Save the generated **Client ID** and **Client Secret**.

## 2. Store the shared client credentials in SSM

```bash
aws ssm put-parameter --name "/gdrive-rag/oauth/client_id" \
  --type SecureString --value "<CLIENT_ID>"

aws ssm put-parameter --name "/gdrive-rag/oauth/client_secret" \
  --type SecureString --value "<CLIENT_SECRET>"
```

## 3. Get a refresh token for each account

Run this once **per Google account** (it opens a browser for that account to
log in and consent — use an incognito window if you need to do several
accounts back to back without mixing up sessions):

```bash
pip install google-auth-oauthlib
python3 get_refresh_token.py
```

`get_refresh_token.py`:

```python
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

flow = InstalledAppFlow.from_client_config(
    {
        "installed": {
            "client_id": "<CLIENT_ID>",
            "client_secret": "<CLIENT_SECRET>",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": ["http://localhost"],
        }
    },
    scopes=SCOPES,
)
creds = flow.run_local_server(port=0)
print("Refresh token:", creds.refresh_token)
```

Run it, sign in as the account you're connecting, and copy the printed
refresh token.

## 4. Store each account's refresh token in SSM

The account id must match one of the entries in the `google_account_ids`
Terraform variable (e.g. `"personal"`, `"work"`, `"family1"` ...):

```bash
aws ssm put-parameter --name "/gdrive-rag/accounts/personal/refresh-token" \
  --type SecureString --value "<REFRESH_TOKEN>"
```

Repeat steps 3–4 for every account (up to 5).

## Notes

- Refresh tokens for apps in "Testing" mode can expire after 7 days of
  inactivity in some cases — if the sync Lambda starts failing with an
  `invalid_grant` error after a long gap, just re-run step 3 for that
  account. Publishing the OAuth consent screen (still without needing full
  Google verification, since you're only requesting the read-only Drive
  scope) avoids this.
- Scope is `drive.readonly` — this pipeline never writes to Drive.
