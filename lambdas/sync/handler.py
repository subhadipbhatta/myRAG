"""
Daily sync Lambda.

For each connected Google Drive account:
  - first run  -> full file listing (backfill), then remember a changes.list
                  start token
  - later runs -> only what changed since the last stored token

Downloads/exports each changed file into the raw S3 bucket and pushes one
SQS message per file for the process Lambda to pick up. Deleted files get a
"deleted" message so process can remove their vectors.

This function intentionally does the *listing and fetching* only - text
extraction, chunking, and embedding all happen in the process Lambda so that
one slow/broken file can't block the whole sync run (SQS + per-message retry
handles that instead).
"""
import json
import logging
import os
import time

import boto3
from boto3.dynamodb.conditions import Key
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
import io

logger = logging.getLogger()
logger.setLevel(logging.INFO)

RAW_BUCKET = os.environ["RAW_BUCKET"]
PROCESS_QUEUE_URL = os.environ["PROCESS_QUEUE_URL"]
STATE_TABLE = os.environ["STATE_TABLE"]
USERS_TABLE = os.environ["USERS_TABLE"]
LINKED_ACCOUNTS_TABLE = os.environ["LINKED_ACCOUNTS_TABLE"]
SSM_PREFIX = os.environ["SSM_PREFIX"]
ACCOUNT_IDS = [a.strip() for a in os.environ["ACCOUNT_IDS"].split(",") if a.strip()]

ssm = boto3.client("ssm")
s3 = boto3.client("s3")
sqs = boto3.client("sqs")
dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(STATE_TABLE)
users_table = dynamodb.Table(USERS_TABLE)
linked_accounts_table = dynamodb.Table(LINKED_ACCOUNTS_TABLE)

DRIVE_FIELDS = "id,name,mimeType,modifiedTime,md5Checksum,webViewLink,trashed,parents,size"
GOOGLE_EXPORTS = {
    "application/vnd.google-apps.document": ("text/plain", ".txt"),
    "application/vnd.google-apps.spreadsheet": ("text/csv", ".csv"),
    "application/vnd.google-apps.presentation": ("text/plain", ".txt"),
}
SKIP_MIME_TYPES = {"application/vnd.google-apps.folder", "application/vnd.google-apps.shortcut"}

# Anything that isn't a Google-native export AND isn't one of these gets
# skipped entirely (not downloaded) - this is a personal-document RAG, not a
# file backup, so there's no reason to pull photos/videos/zip archives etc.
# into memory. This is also what prevents a single huge file (a video backed
# up from Google Photos into Drive, for example) from OOM-crashing the
# sync Lambda.
SUPPORTED_BINARY_MIME_TYPES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/plain",
    "text/csv",
}
MAX_FILE_SIZE_BYTES = 20 * 1024 * 1024  # 20MB - generous for text documents


def _get_ssm(name, with_decryption=True):
    resp = ssm.get_parameter(Name=name, WithDecryption=with_decryption)
    return resp["Parameter"]["Value"]


def _drive_client(account_id):
    client_id = _get_ssm(f"{SSM_PREFIX}/oauth/client_id")
    client_secret = _get_ssm(f"{SSM_PREFIX}/oauth/client_secret")
    refresh_token = _get_ssm(f"{SSM_PREFIX}/accounts/{account_id}/refresh-token")

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=["https://www.googleapis.com/auth/drive.readonly"],
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _drive_client_web(refresh_token):
    """Same idea as _drive_client, but for self-service users: the refresh
    token was issued via the Web OAuth client (from the browser consent
    flow), not the Desktop client used for the fixed accounts above - Google
    refresh tokens are only valid with the client that issued them."""
    client_id = _get_ssm(f"{SSM_PREFIX}/oauth-web/client_id")
    client_secret = _get_ssm(f"{SSM_PREFIX}/oauth-web/client_secret")
    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=client_id,
        client_secret=client_secret,
        scopes=["https://www.googleapis.com/auth/drive.readonly"],
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def _list_folder_recursive(drive, folder_id):
    """Yields file metadata for every non-folder file under folder_id,
    walking subfolders depth-first. No changes.list cursor here - on-demand
    indexing is a one-shot action the user explicitly triggered, not a
    recurring daily sync."""
    stack = [folder_id]
    while stack:
        current = stack.pop()
        page_token = None
        while True:
            resp = drive.files().list(
                q=f"'{current}' in parents and trashed = false",
                fields=f"nextPageToken, files({DRIVE_FIELDS})",
                pageSize=200,
                pageToken=page_token,
            ).execute()
            for f in resp.get("files", []):
                if f.get("mimeType") == "application/vnd.google-apps.folder":
                    stack.append(f["id"])
                else:
                    yield f
            page_token = resp.get("nextPageToken")
            if not page_token:
                break


def _list_drive_flat(drive):
    """Yields file metadata for every non-folder file visible to the account,
    regardless of where it sits in the folder tree - used for whole-Drive
    on-demand indexing instead of walking a single folder's subtree."""
    page_token = None
    while True:
        resp = drive.files().list(
            q="trashed = false",
            fields=f"nextPageToken, files({DRIVE_FIELDS})",
            pageSize=200,
            pageToken=page_token,
        ).execute()
        for f in resp.get("files", []):
            if f.get("mimeType") != "application/vnd.google-apps.folder":
                yield f
        page_token = resp.get("nextPageToken")
        if not page_token:
            break


def _linked_accounts(user_id):
    resp = linked_accounts_table.query(KeyConditionExpression=Key("user_id").eq(user_id))
    return resp.get("Items", [])


def _sync_on_demand_user(user_id, max_files):
    linked = _linked_accounts(user_id)
    if not linked:
        raise RuntimeError(f"No linked accounts on file for user {user_id}")

    user_record = users_table.get_item(Key={"user_id": user_id}).get("Item") or {}
    # Cumulative across runs *and* across all linked accounts - resumed from
    # the last known total instead of restarting at zero, so a capped run
    # followed by a re-index accumulates progress rather than overwriting it.
    total_files_indexed = int(user_record.get("files_indexed") or 0)
    any_capped = False

    for linked_account in linked:
        linked_account_id = linked_account["linked_account_id"]
        refresh_token = linked_account.get("refresh_token")
        if not refresh_token:
            logger.warning("Linked account %s/%s has no refresh token - skipping", user_id, linked_account_id)
            continue

        account_id = f"{user_id}#{linked_account_id}"
        drive = _drive_client_web(refresh_token)
        root_folder_id = linked_account.get("root_folder_id")
        account_files_indexed = int(linked_account.get("files_indexed") or 0)
        new_this_account = 0
        capped = False

        file_iter = _list_folder_recursive(drive, root_folder_id) if root_folder_id else _list_drive_flat(drive)
        for file_meta in file_iter:
            if new_this_account >= max_files:
                capped = True
                any_capped = True
                logger.warning("Account %s hit max_files cap (%d) for this run - stopping listing early", account_id, max_files)
                break
            # Only files actually queued (new/changed/deleted) count against
            # the per-account, per-run cap - files already indexed from a
            # prior run are skipped here for free, which is what lets a
            # re-index pick up where the last capped run left off instead of
            # re-hitting the same cap point.
            if not _handle_file(drive, account_id, file_meta):
                continue
            account_files_indexed += 1
            new_this_account += 1
            total_files_indexed += 1
            # Live progress update per file - lets the chat page show real
            # movement instead of an indefinite spinner. Cheap at this scale
            # (capped at a few hundred files per account per run).
            linked_accounts_table.update_item(
                Key={"user_id": user_id, "linked_account_id": linked_account_id},
                UpdateExpression="SET files_indexed = :n",
                ExpressionAttributeValues={":n": account_files_indexed},
            )
            users_table.update_item(
                Key={"user_id": user_id},
                UpdateExpression="SET files_indexed = :n, updated_at = :t",
                ExpressionAttributeValues={":n": total_files_indexed, ":t": int(time.time())},
            )

        logger.info(
            "On-demand sync for %s complete: %d new this run, %d total for this account%s",
            account_id, new_this_account, account_files_indexed, " (capped)" if capped else "",
        )

    users_table.update_item(
        Key={"user_id": user_id},
        UpdateExpression="SET index_status = :s, files_indexed = :n, updated_at = :t",
        ExpressionAttributeValues={
            ":s": "ready_capped" if any_capped else "ready",
            ":n": total_files_indexed,
            ":t": int(time.time()),
        },
    )
    logger.info(
        "On-demand sync for user %s complete across %d linked account(s): %d total files indexed%s",
        user_id, len(linked), total_files_indexed, " (capped)" if any_capped else "",
    )


def _get_cursor(account_id):
    resp = table.get_item(Key={"pk": account_id, "sk": "CURSOR"})
    return resp.get("Item", {}).get("page_token")


def _save_cursor(account_id, page_token):
    table.put_item(Item={"pk": account_id, "sk": "CURSOR", "page_token": page_token, "updated_at": int(time.time())})


def _download_file(drive, file_id, mime_type):
    """Returns (bytes, content_type) for a Drive file, exporting Google-native
    types to plain text/csv and downloading everything else as-is."""
    if mime_type in GOOGLE_EXPORTS:
        export_mime, _ext = GOOGLE_EXPORTS[mime_type]
        request = drive.files().export_media(fileId=file_id, mimeType=export_mime)
        content_type = export_mime
    else:
        request = drive.files().get_media(fileId=file_id)
        content_type = mime_type

    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _status, done = downloader.next_chunk()
    return buf.getvalue(), content_type


def _queue_message(account_id, file_meta, s3_key, deleted=False, content_type=None):
    body = {
        "account_id": account_id,
        "file_id": file_meta["id"],
        "name": file_meta.get("name"),
        "mime_type": file_meta.get("mimeType"),
        "stored_content_type": content_type,
        "web_view_link": file_meta.get("webViewLink"),
        "modified_time": file_meta.get("modifiedTime"),
        "md5_checksum": file_meta.get("md5Checksum"),
        "s3_key": s3_key,
        "deleted": deleted,
    }
    sqs.send_message(QueueUrl=PROCESS_QUEUE_URL, MessageBody=json.dumps(body))


def _already_current(account_id, file_meta):
    """Skip files we've already embedded at this checksum - this is what
    keeps ongoing embedding cost tied to *changed* content, not total corpus
    size."""
    resp = table.get_item(Key={"pk": account_id, "sk": f"FILE#{file_meta['id']}"})
    item = resp.get("Item")
    if not item:
        return False
    checksum = file_meta.get("md5Checksum")
    if checksum and item.get("md5_checksum") == checksum:
        return True
    return item.get("modified_time") == file_meta.get("modifiedTime")


def _is_supported(file_meta):
    mime_type = file_meta.get("mimeType")
    if mime_type in GOOGLE_EXPORTS:
        return True
    if mime_type not in SUPPORTED_BINARY_MIME_TYPES:
        return False
    size = file_meta.get("size")
    if size is not None and int(size) > MAX_FILE_SIZE_BYTES:
        logger.info("Skipping %s (%s) - %s bytes exceeds %s cap", file_meta.get("name"), file_meta.get("id"), size, MAX_FILE_SIZE_BYTES)
        return False
    return True


def _handle_file(drive, account_id, file_meta):
    """Returns True if this file was actually queued (new/changed content or
    a deletion), False if it was skipped - callers that cap per-run work
    (on-demand indexing) count only the True case, so already-indexed files
    don't eat into the cap on a re-run."""
    file_id = file_meta["id"]
    if file_meta.get("trashed"):
        _queue_message(account_id, file_meta, s3_key=None, deleted=True)
        return True
    if file_meta.get("mimeType") in SKIP_MIME_TYPES:
        return False
    if not _is_supported(file_meta):
        return False
    if _already_current(account_id, file_meta):
        return False

    try:
        content, content_type = _download_file(drive, file_id, file_meta.get("mimeType"))
    except Exception:
        logger.exception("Failed to download file %s for account %s", file_id, account_id)
        return False

    s3_key = f"{account_id}/{file_id}"
    s3.put_object(Bucket=RAW_BUCKET, Key=s3_key, Body=content, ContentType=content_type)
    _queue_message(account_id, file_meta, s3_key=s3_key, deleted=False, content_type=content_type)
    return True


def _sync_account(account_id):
    drive = _drive_client(account_id)
    cursor = _get_cursor(account_id)

    if cursor is None:
        logger.info("No cursor for %s - running full backfill listing", account_id)
        page_token = None
        while True:
            resp = drive.files().list(
                q="trashed = false",
                fields=f"nextPageToken, files({DRIVE_FIELDS})",
                pageSize=200,
                pageToken=page_token,
            ).execute()
            for f in resp.get("files", []):
                _handle_file(drive, account_id, f)
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        start_token = drive.changes().getStartPageToken().execute()["startPageToken"]
        _save_cursor(account_id, start_token)
        return

    page_token = cursor
    while page_token:
        resp = drive.changes().list(
            pageToken=page_token,
            fields=f"nextPageToken, newStartPageToken, changes(fileId, removed, file({DRIVE_FIELDS}))",
            pageSize=200,
        ).execute()
        for change in resp.get("changes", []):
            if change.get("removed"):
                _queue_message(account_id, {"id": change["fileId"]}, s3_key=None, deleted=True)
            elif change.get("file"):
                _handle_file(drive, account_id, change["file"])
        if resp.get("newStartPageToken"):
            _save_cursor(account_id, resp["newStartPageToken"])
            page_token = None
        else:
            page_token = resp.get("nextPageToken")


def lambda_handler(event, context):
    if event.get("mode") == "on_demand":
        user_id = event["user_id"]
        max_files = int(event.get("max_files", 300))
        try:
            _sync_on_demand_user(user_id, max_files)
            return {"status": "ok", "user_id": user_id}
        except Exception:
            logger.exception("On-demand sync failed for user %s", user_id)
            try:
                users_table.update_item(
                    Key={"user_id": user_id},
                    UpdateExpression="SET index_status = :s, index_error = :e, updated_at = :t",
                    ExpressionAttributeValues={
                        ":s": "failed",
                        ":e": "Indexing failed - check CloudWatch Logs.",
                        ":t": int(time.time()),
                    },
                )
            except Exception:
                logger.exception("Failed to record failure status for user %s", user_id)
            return {"status": "error", "user_id": user_id}

    results = {}
    for account_id in ACCOUNT_IDS:
        try:
            _sync_account(account_id)
            results[account_id] = "ok"
        except Exception:
            logger.exception("Sync failed for account %s", account_id)
            results[account_id] = "error"
    logger.info("Sync summary: %s", results)
    return results
