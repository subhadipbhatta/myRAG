"""
Session Lambda: endpoints behind one Function URL, gated by the signed
session token issued by the oauth-callback Lambda.

  POST /start-index          { "drive_url": "...", "entire_drive": bool }
                              -> kicks off on-demand indexing across every linked account
  GET  /status                -> current indexing status
  GET  /accounts              -> list this user's linked Drive accounts
  POST /accounts/link-start   -> mints a signed state for linking one more account (capped)
  DELETE /accounts/{id}       -> unlink an account and purge everything indexed for it

A single Function URL doesn't do path routing on its own, so this dispatches
manually off the request path and method.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import re
import time
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key

logger = logging.getLogger()
logger.setLevel(logging.INFO)

USERS_TABLE = os.environ["USERS_TABLE"]
LINKED_ACCOUNTS_TABLE = os.environ["LINKED_ACCOUNTS_TABLE"]
STATE_TABLE = os.environ["STATE_TABLE"]
RAW_BUCKET = os.environ["RAW_BUCKET"]
VECTOR_BUCKET = os.environ["VECTOR_BUCKET"]
VECTOR_INDEX = os.environ["VECTOR_INDEX"]
SESSION_SIGNING_KEY = os.environ["SESSION_SIGNING_KEY"]
SYNC_FUNCTION_NAME = os.environ["SYNC_FUNCTION_NAME"]
MAX_FILES_PER_USER = int(os.environ["MAX_FILES_PER_USER"])
MAX_LINKED_ACCOUNTS = int(os.environ["MAX_LINKED_ACCOUNTS"])
LINK_STATE_TTL_SECS = 600  # plenty for a Google consent redirect round-trip

dynamodb = boto3.resource("dynamodb")
users_table = dynamodb.Table(USERS_TABLE)
linked_accounts_table = dynamodb.Table(LINKED_ACCOUNTS_TABLE)
state_table = dynamodb.Table(STATE_TABLE)
lambda_client = boto3.client("lambda")
s3 = boto3.client("s3")
s3vectors = boto3.client("s3vectors")

DRIVE_URL_PATTERNS = [
    re.compile(r"/folders/([a-zA-Z0-9_-]+)"),
    re.compile(r"/file/d/([a-zA-Z0-9_-]+)"),
    re.compile(r"[?&]id=([a-zA-Z0-9_-]+)"),
]


def _extract_folder_id(drive_url):
    # "My Drive" root has no folder id in the URL at all - Google reserves
    # the literal string "root" as a stand-in for it, and it works directly
    # in files.list queries and as a fileId, same as a real folder id.
    if "/my-drive" in drive_url or drive_url.strip().rstrip("/") in (
        "https://drive.google.com/drive",
        "https://drive.google.com",
    ):
        return "root"
    for pattern in DRIVE_URL_PATTERNS:
        m = pattern.search(drive_url)
        if m:
            return m.group(1)
    if re.fullmatch(r"[a-zA-Z0-9_-]{10,}", drive_url.strip()):
        return drive_url.strip()
    return None


def _verify_session_token(token):
    try:
        payload_b64, sig = token.split(".", 1)
        expected_sig = hmac.new(SESSION_SIGNING_KEY.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        padded = payload_b64 + "=" * (-len(payload_b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


def _sign_state(link_to_user_id):
    """Same HMAC scheme as session tokens, verified on the other end by
    oauth_callback's _verify_state - authorizes linking one more account to
    this specific user_id, short-lived since it only needs to survive one
    Google consent redirect round-trip."""
    payload = {"link_to_user_id": link_to_user_id, "exp": int(time.time()) + LINK_STATE_TTL_SECS}
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(SESSION_SIGNING_KEY.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{sig}"


def _headers_lower(event):
    return {k.lower(): v for k, v in (event.get("headers") or {}).items()}


def _authorized_user(event):
    token = _headers_lower(event).get("x-session-token")
    if not token:
        return None
    return _verify_session_token(token)


def _json_default(obj):
    # DynamoDB numbers come back as Decimal via boto3's resource layer, which
    # the stdlib json module can't serialize on its own.
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else float(obj)
    raise TypeError(f"Object of type {obj.__class__.__name__} is not JSON serializable")


def _response(status_code, body_dict):
    return {
        "statusCode": status_code,
        "headers": {"content-type": "application/json"},
        "body": json.dumps(body_dict, default=_json_default),
    }


def _linked_accounts(user_id):
    resp = linked_accounts_table.query(KeyConditionExpression=Key("user_id").eq(user_id))
    return resp.get("Items", [])


def _handle_start_index(event, user):
    user_id = user["user_id"]
    try:
        body = json.loads(event.get("body", "{}") or "{}")
    except json.JSONDecodeError:
        return _response(400, {"error": "Invalid JSON body."})

    drive_url = (body.get("drive_url") or "").strip()
    entire_drive = bool(body.get("entire_drive")) or not drive_url

    if entire_drive:
        default_folder_id = None
    else:
        default_folder_id = _extract_folder_id(drive_url)
        if not default_folder_id:
            return _response(400, {"error": "Could not parse a Drive folder/file id from that URL."})

    linked = _linked_accounts(user_id)
    if not linked:
        return _response(403, {"error": "No connected Google account found for this session - please reconnect."})

    record = users_table.get_item(Key={"user_id": user_id}).get("Item") or {}
    if record.get("index_status") == "indexing":
        return _response(409, {"error": "An indexing job is already running for this account."})

    # The chosen scope (whole Drive, or a specific folder) only applies to
    # accounts that don't already have one - a previously-linked account
    # keeps whatever scope it was given when it was first indexed, so
    # re-index doesn't silently change an existing account's scope out from
    # under it.
    for item in linked:
        if item.get("root_folder_id") is None:
            linked_accounts_table.update_item(
                Key={"user_id": user_id, "linked_account_id": item["linked_account_id"]},
                UpdateExpression="SET root_folder_id = :f",
                ExpressionAttributeValues={":f": default_folder_id},
            )

    users_table.update_item(
        Key={"user_id": user_id},
        UpdateExpression="SET index_status = :s, updated_at = :t REMOVE index_error",
        ExpressionAttributeValues={
            ":s": "indexing",
            ":t": int(time.time()),
        },
    )

    lambda_client.invoke(
        FunctionName=SYNC_FUNCTION_NAME,
        InvocationType="Event",
        Payload=json.dumps({
            "mode": "on_demand",
            "user_id": user_id,
            "max_files": MAX_FILES_PER_USER,
        }),
    )

    return _response(202, {"status": "indexing"})


def _handle_status(event, user):
    record = users_table.get_item(Key={"user_id": user["user_id"]}).get("Item") or {}
    return _response(200, {
        "status": record.get("index_status", "new"),
        "files_indexed": record.get("files_indexed", 0),
        "chunks_indexed": record.get("chunks_indexed", 0),
        "error": record.get("index_error"),
    })


def _handle_accounts_list(event, user):
    linked = _linked_accounts(user["user_id"])
    accounts = [{
        "linked_account_id": item["linked_account_id"],
        "google_email": item.get("google_email"),
        "files_indexed": item.get("files_indexed", 0),
        "linked_at": item.get("linked_at"),
        "root_folder_id": item.get("root_folder_id"),
    } for item in linked]
    accounts.sort(key=lambda a: a["linked_account_id"])
    return _response(200, {"accounts": accounts, "max_linked_accounts": MAX_LINKED_ACCOUNTS})


def _handle_link_start(event, user):
    linked = _linked_accounts(user["user_id"])
    if len(linked) >= MAX_LINKED_ACCOUNTS:
        return _response(409, {"error": f"You've already linked the maximum of {MAX_LINKED_ACCOUNTS} accounts."})
    return _response(200, {"state": _sign_state(user["user_id"])})


def _delete_account_vectors(account_id):
    """Lists every vector in the shared index and deletes the ones tagged
    with this account_id - S3 Vectors has no server-side filter-delete, and
    PutVectors/DeleteVectors cap at 500 items per call, so this both filters
    and batches client-side."""
    next_token = None
    keys_to_delete = []
    while True:
        kwargs = {"vectorBucketName": VECTOR_BUCKET, "indexName": VECTOR_INDEX, "returnMetadata": True}
        if next_token:
            kwargs["nextToken"] = next_token
        resp = s3vectors.list_vectors(**kwargs)
        for v in resp.get("vectors", []):
            if v.get("metadata", {}).get("account_id") == account_id:
                keys_to_delete.append(v["key"])
        next_token = resp.get("nextToken")
        if not next_token:
            break
    for i in range(0, len(keys_to_delete), 500):
        s3vectors.delete_vectors(vectorBucketName=VECTOR_BUCKET, indexName=VECTOR_INDEX, keys=keys_to_delete[i:i + 500])
    return len(keys_to_delete)


def _delete_account_state(account_id):
    resp = state_table.query(KeyConditionExpression=Key("pk").eq(account_id))
    items = resp.get("Items", [])
    while "LastEvaluatedKey" in resp:
        resp = state_table.query(KeyConditionExpression=Key("pk").eq(account_id), ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    for item in items:
        state_table.delete_item(Key={"pk": item["pk"], "sk": item["sk"]})


def _delete_account_raw_files(account_id):
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=RAW_BUCKET, Prefix=f"{account_id}/"):
        objects = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        if objects:
            s3.delete_objects(Bucket=RAW_BUCKET, Delete={"Objects": objects})


def _handle_unlink(event, user, linked_account_id):
    user_id = user["user_id"]
    existing = linked_accounts_table.get_item(Key={"user_id": user_id, "linked_account_id": linked_account_id}).get("Item")
    if not existing:
        return _response(404, {"error": "No such linked account."})

    account_id = f"{user_id}#{linked_account_id}"
    vectors_deleted = _delete_account_vectors(account_id)
    _delete_account_state(account_id)
    _delete_account_raw_files(account_id)

    linked_accounts_table.delete_item(Key={"user_id": user_id, "linked_account_id": linked_account_id})

    record = users_table.get_item(Key={"user_id": user_id}).get("Item") or {}
    remaining = [a for a in (record.get("linked_accounts") or []) if a != linked_account_id]
    users_table.update_item(
        Key={"user_id": user_id},
        UpdateExpression="SET linked_accounts = :la, updated_at = :t",
        ExpressionAttributeValues={":la": remaining, ":t": int(time.time())},
    )

    logger.info("Unlinked %s for user %s (%d vectors removed)", linked_account_id, user_id, vectors_deleted)
    return _response(200, {"status": "unlinked", "linked_account_id": linked_account_id})


def lambda_handler(event, context):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = event.get("rawPath", "/").rstrip("/")

    user = _authorized_user(event)
    if not user:
        return _response(401, {"error": "Missing or invalid session token - please reconnect your Google account."})

    try:
        if path.endswith("start-index") and method == "POST":
            return _handle_start_index(event, user)
        if path.endswith("status") and method == "GET":
            return _handle_status(event, user)
        if path.endswith("accounts/link-start") and method == "POST":
            return _handle_link_start(event, user)
        if path.endswith("/accounts") and method == "GET":
            return _handle_accounts_list(event, user)
        unlink_match = re.search(r"/accounts/([^/]+)$", path)
        if unlink_match and method == "DELETE":
            return _handle_unlink(event, user, unlink_match.group(1))
        return _response(404, {"error": "Unknown route."})
    except Exception:
        logger.exception("Session request failed")
        return _response(500, {"error": "Internal error - check CloudWatch Logs for details."})
