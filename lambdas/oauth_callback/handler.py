"""
OAuth callback Lambda for the self-service chat flow.

Google redirects the browser here after the user grants (or denies) access,
for two distinct flows distinguished by the signed `state` parameter:

  - Login (no state, or state doesn't verify): resolves the signed-in
    person's stable Google account id (sub) and email, upserts their
    app-identity row in the users table, and issues a session token. On a
    brand-new signup this same consent also becomes their first linked
    Drive account ("acct-1"), so a first-time user lands with something
    already connected instead of an empty accounts list.
  - Link (state carries a signed link_to_user_id, minted by session's
    POST /accounts/link-start): the consent just granted belongs to a
    *different* Google account the already-signed-in person wants to add -
    written into the linked_accounts table under a fresh slot instead of
    touching the users table's identity fields. No new session token is
    issued; the browser's existing one is still valid.

No third-party dependencies - everything here uses the standard library plus
boto3, which is already present in the Lambda runtime, to keep packaging simple.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import time
import urllib.parse
import urllib.request

import boto3
from boto3.dynamodb.conditions import Key

logger = logging.getLogger()
logger.setLevel(logging.INFO)

USERS_TABLE = os.environ["USERS_TABLE"]
LINKED_ACCOUNTS_TABLE = os.environ["LINKED_ACCOUNTS_TABLE"]
SSM_PREFIX = os.environ["SSM_PREFIX"]
SESSION_SIGNING_KEY = os.environ["SESSION_SIGNING_KEY"]
SESSION_TOKEN_TTL_SECS = int(os.environ["SESSION_TOKEN_TTL_SECS"])
CHAT_PAGE_URL = os.environ["CHAT_PAGE_URL"]
OAUTH_REDIRECT_URI = os.environ["OAUTH_REDIRECT_URI"]
MAX_LINKED_ACCOUNTS = int(os.environ["MAX_LINKED_ACCOUNTS"])

ssm = boto3.client("ssm")
dynamodb = boto3.resource("dynamodb")
users_table = dynamodb.Table(USERS_TABLE)
linked_accounts_table = dynamodb.Table(LINKED_ACCOUNTS_TABLE)

TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
TOKENINFO_ENDPOINT = "https://oauth2.googleapis.com/tokeninfo"


def _get_web_client_credentials():
    resp = ssm.get_parameters(
        Names=[f"{SSM_PREFIX}/oauth-web/client_id", f"{SSM_PREFIX}/oauth-web/client_secret"],
        WithDecryption=True,
    )
    values = {p["Name"].rsplit("/", 1)[-1]: p["Value"] for p in resp["Parameters"]}
    return values["client_id"], values["client_secret"]


def _post_form(url, fields):
    data = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())


def _get(url, params):
    full_url = f"{url}?{urllib.parse.urlencode(params)}"
    with urllib.request.urlopen(full_url) as resp:
        return json.loads(resp.read())


def _sign_session_token(user_id, email):
    payload = {"user_id": user_id, "email": email, "exp": int(time.time()) + SESSION_TOKEN_TTL_SECS}
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(SESSION_SIGNING_KEY.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{sig}"


def _verify_state(state):
    """Verifies a signed state string minted by session's POST
    /accounts/link-start (same HMAC scheme as session tokens, just a
    different payload shape) - returns the link_to_user_id it authorizes,
    or None if the state is missing, invalid, expired, or tampered with."""
    if not state:
        return None
    try:
        payload_b64, sig = state.split(".", 1)
        expected_sig = hmac.new(SESSION_SIGNING_KEY.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        if payload.get("exp", 0) < time.time():
            return None
        return payload.get("link_to_user_id")
    except Exception:
        return None


def _redirect(location):
    return {"statusCode": 302, "headers": {"Location": location}, "body": ""}


def _next_linked_account_id(user_id):
    resp = linked_accounts_table.query(KeyConditionExpression=Key("user_id").eq(user_id))
    existing_ids = {item["linked_account_id"] for item in resp.get("Items", [])}
    if len(existing_ids) >= MAX_LINKED_ACCOUNTS:
        return None
    for i in range(1, MAX_LINKED_ACCOUNTS + 1):
        slug = f"acct-{i}"
        if slug not in existing_ids:
            return slug
    return None


def _handle_link(link_to_user_id, refresh_token, email):
    slug = _next_linked_account_id(link_to_user_id)
    if not slug:
        return _redirect(f"{CHAT_PAGE_URL}?error=account_limit_reached")

    now = int(time.time())
    linked_accounts_table.put_item(Item={
        "user_id": link_to_user_id,
        "linked_account_id": slug,
        "refresh_token": refresh_token,
        "google_email": email,
        "root_folder_id": None,
        "files_indexed": 0,
        "linked_at": now,
    })

    user_record = users_table.get_item(Key={"user_id": link_to_user_id}).get("Item") or {}
    linked_list = list(user_record.get("linked_accounts") or [])
    if slug not in linked_list:
        linked_list.append(slug)
    users_table.update_item(
        Key={"user_id": link_to_user_id},
        UpdateExpression="SET linked_accounts = :la, updated_at = :t",
        ExpressionAttributeValues={":la": linked_list, ":t": now},
    )

    return _redirect(f"{CHAT_PAGE_URL}#linked=1&linked_email={urllib.parse.quote(email)}")


def _handle_login(user_id, email, refresh_token):
    existing = users_table.get_item(Key={"user_id": user_id}).get("Item")
    if not refresh_token and not existing:
        logger.error("No refresh token available for first-time user %s", user_id)
        return _redirect(f"{CHAT_PAGE_URL}?error=no_refresh_token")

    now = int(time.time())
    users_table.put_item(Item={
        "user_id": user_id,
        "email": email,
        "linked_accounts": existing.get("linked_accounts", []) if existing else [],
        "index_status": existing.get("index_status", "new") if existing else "new",
        "files_indexed": existing.get("files_indexed", 0) if existing else 0,
        "chunks_indexed": existing.get("chunks_indexed", 0) if existing else 0,
        "created_at": existing.get("created_at", now) if existing else now,
        "updated_at": now,
    })

    if not existing:
        # Brand new signup: this same consent doubles as their first linked
        # Drive account.
        linked_accounts_table.put_item(Item={
            "user_id": user_id,
            "linked_account_id": "acct-1",
            "refresh_token": refresh_token,
            "google_email": email,
            "root_folder_id": None,
            "files_indexed": 0,
            "linked_at": now,
        })
        users_table.update_item(
            Key={"user_id": user_id},
            UpdateExpression="SET linked_accounts = :la",
            ExpressionAttributeValues={":la": ["acct-1"]},
        )
    elif refresh_token:
        # Returning user, and Google re-issued a refresh token this time
        # (the login flow always forces prompt=consent) - keep their
        # primary linked account's token current, if they still have one
        # linked under that slot.
        primary = linked_accounts_table.get_item(Key={"user_id": user_id, "linked_account_id": "acct-1"}).get("Item")
        if primary:
            linked_accounts_table.update_item(
                Key={"user_id": user_id, "linked_account_id": "acct-1"},
                UpdateExpression="SET refresh_token = :rt",
                ExpressionAttributeValues={":rt": refresh_token},
            )

    session_token = _sign_session_token(user_id, email)
    return _redirect(f"{CHAT_PAGE_URL}#session={session_token}&email={urllib.parse.quote(email)}")


def lambda_handler(event, context):
    params = event.get("queryStringParameters") or {}

    if params.get("error"):
        logger.warning("OAuth consent denied or errored: %s", params.get("error"))
        return _redirect(f"{CHAT_PAGE_URL}?error={urllib.parse.quote(params['error'])}")

    code = params.get("code")
    if not code:
        return _redirect(f"{CHAT_PAGE_URL}?error=missing_code")

    link_to_user_id = _verify_state(params.get("state"))

    try:
        client_id, client_secret = _get_web_client_credentials()

        tokens = _post_form(TOKEN_ENDPOINT, {
            "code": code,
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": OAUTH_REDIRECT_URI,
            "grant_type": "authorization_code",
        })

        id_token = tokens.get("id_token")
        refresh_token = tokens.get("refresh_token")  # only present on first consent (or with prompt=consent)

        claims = _get(TOKENINFO_ENDPOINT, {"id_token": id_token})
        if claims.get("aud") != client_id:
            logger.error("id_token audience mismatch")
            return _redirect(f"{CHAT_PAGE_URL}?error=token_audience_mismatch")

        google_sub = claims["sub"]
        email = claims.get("email", "")

        if link_to_user_id:
            if not refresh_token:
                logger.error("No refresh token available while linking an account for %s", link_to_user_id)
                return _redirect(f"{CHAT_PAGE_URL}?error=no_refresh_token")
            return _handle_link(link_to_user_id, refresh_token, email)

        return _handle_login(google_sub, email, refresh_token)

    except Exception:
        logger.exception("OAuth callback failed")
        return _redirect(f"{CHAT_PAGE_URL}?error=internal_error")
