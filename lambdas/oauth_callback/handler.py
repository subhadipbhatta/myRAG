"""
OAuth callback Lambda for the self-service chat flow.

Google redirects the browser here after the user grants (or denies) Drive
access. This function exchanges the authorization code for tokens, resolves
the user's stable Google account id (sub) and email, upserts a record in the
users table, issues a short-lived signed session token, and redirects the
browser on to the chat page with that token in the URL fragment (fragments
never reach a server, so the token is never logged in transit).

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

logger = logging.getLogger()
logger.setLevel(logging.INFO)

USERS_TABLE = os.environ["USERS_TABLE"]
SSM_PREFIX = os.environ["SSM_PREFIX"]
SESSION_SIGNING_KEY = os.environ["SESSION_SIGNING_KEY"]
SESSION_TOKEN_TTL_SECS = int(os.environ["SESSION_TOKEN_TTL_SECS"])
CHAT_PAGE_URL = os.environ["CHAT_PAGE_URL"]
OAUTH_REDIRECT_URI = os.environ["OAUTH_REDIRECT_URI"]

ssm = boto3.client("ssm")
dynamodb = boto3.resource("dynamodb")
users_table = dynamodb.Table(USERS_TABLE)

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


def _redirect(location):
    return {"statusCode": 302, "headers": {"Location": location}, "body": ""}


def lambda_handler(event, context):
    params = event.get("queryStringParameters") or {}

    if params.get("error"):
        logger.warning("OAuth consent denied or errored: %s", params.get("error"))
        return _redirect(f"{CHAT_PAGE_URL}?error={urllib.parse.quote(params['error'])}")

    code = params.get("code")
    if not code:
        return _redirect(f"{CHAT_PAGE_URL}?error=missing_code")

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

        user_id = claims["sub"]
        email = claims.get("email", "")

        existing = users_table.get_item(Key={"user_id": user_id}).get("Item")

        if not refresh_token and existing and existing.get("refresh_token"):
            # Google only re-sends a refresh_token on first consent (or when
            # prompt=consent is forced) - reuse the one already on file.
            refresh_token = existing["refresh_token"]

        if not refresh_token:
            logger.error("No refresh token available for user %s", user_id)
            return _redirect(f"{CHAT_PAGE_URL}?error=no_refresh_token")

        now = int(time.time())
        users_table.put_item(Item={
            "user_id": user_id,
            "email": email,
            "refresh_token": refresh_token,
            "index_status": existing.get("index_status", "new") if existing else "new",
            "root_folder_id": existing.get("root_folder_id") if existing else None,
            "files_indexed": existing.get("files_indexed", 0) if existing else 0,
            "chunks_indexed": existing.get("chunks_indexed", 0) if existing else 0,
            "created_at": existing.get("created_at", now) if existing else now,
            "updated_at": now,
        })

        session_token = _sign_session_token(user_id, email)
        return _redirect(f"{CHAT_PAGE_URL}#session={session_token}&email={urllib.parse.quote(email)}")

    except Exception:
        logger.exception("OAuth callback failed")
        return _redirect(f"{CHAT_PAGE_URL}?error=internal_error")
