"""
Session Lambda: two endpoints behind one Function URL, gated by the signed
session token issued by the oauth-callback Lambda.

  POST /start-index  { "drive_url": "..." }  -> kicks off on-demand indexing
  GET  /status                                -> current indexing status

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

logger = logging.getLogger()
logger.setLevel(logging.INFO)

USERS_TABLE = os.environ["USERS_TABLE"]
SESSION_SIGNING_KEY = os.environ["SESSION_SIGNING_KEY"]
SYNC_FUNCTION_NAME = os.environ["SYNC_FUNCTION_NAME"]
MAX_FILES_PER_USER = int(os.environ["MAX_FILES_PER_USER"])

dynamodb = boto3.resource("dynamodb")
users_table = dynamodb.Table(USERS_TABLE)
lambda_client = boto3.client("lambda")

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


def _handle_start_index(event, user):
    user_id = user["user_id"]
    try:
        body = json.loads(event.get("body", "{}") or "{}")
    except json.JSONDecodeError:
        return _response(400, {"error": "Invalid JSON body."})

    drive_url = (body.get("drive_url") or "").strip()
    if not drive_url:
        return _response(400, {"error": "Request body must include \'drive_url\'."})

    folder_id = _extract_folder_id(drive_url)
    if not folder_id:
        return _response(400, {"error": "Could not parse a Drive folder/file id from that URL."})

    record = users_table.get_item(Key={"user_id": user_id}).get("Item")
    if not record or not record.get("refresh_token"):
        return _response(403, {"error": "No connected Google account found for this session - please reconnect."})

    if record.get("index_status") == "indexing":
        return _response(409, {"error": "An indexing job is already running for this account."})

    users_table.update_item(
        Key={"user_id": user_id},
        UpdateExpression="SET root_folder_id = :f, index_status = :s, updated_at = :t REMOVE index_error",
        ExpressionAttributeValues={
            ":f": folder_id,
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
            "root_folder_id": folder_id,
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
        return _response(404, {"error": "Unknown route."})
    except Exception:
        logger.exception("Session request failed")
        return _response(500, {"error": "Internal error - check CloudWatch Logs for details."})
