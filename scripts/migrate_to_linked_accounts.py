#!/usr/bin/env python3
"""
One-time migration: moves existing single-account self-service users onto
the multi-account linked_accounts model (see
docs/PRD-multi-account-linking.md, Feature 1, Decision 1: rewrite in place).

For each row in the users table that still has a bare `refresh_token` (the
old single-account scheme, i.e. not yet migrated):
  1. Create a linked_accounts_table row for it as "acct-1" (refresh_token,
     root_folder_id, files_indexed, google_email carried over).
  2. Move its sync-state FILE# items from pk=<user_id> to
     pk=<user_id>#acct-1.
  3. Rewrite its vector metadata/keys from account_id=<user_id> to
     account_id=<user_id>#acct-1 (new vectors are written before the old
     ones are deleted, so a failure mid-run never leaves a file with zero
     vectors).
  4. Update the user row: remove refresh_token/root_folder_id, set
     linked_accounts=["acct-1"].

Raw S3 objects under the old <user_id>/<file_id> key are deliberately left
in place - they're only read once during processing (already done) and get
rewritten under the new key automatically the next time that file changes
and is re-synced. Not migrated by this script; cleaning up the old objects
is an optional, separate `aws s3 rm` if you want to reclaim the space.

Defaults to a DRY RUN that only reads and prints what it would do - safe to
run at any time. Pass --apply to actually write. --apply requires the
linked_accounts DynamoDB table (Checkpoint A terraform) to already be
deployed; dry-run works without it.
"""
import argparse

import boto3
from boto3.dynamodb.conditions import Key

REGION = "us-east-1"
USERS_TABLE = "gdrive-rag-users"
LINKED_ACCOUNTS_TABLE = "gdrive-rag-linked-accounts"
STATE_TABLE = "gdrive-rag-sync-state"
VECTOR_BUCKET = "gdrive-rag-vectors-f12e97"
VECTOR_INDEX = "gdrive-rag-chunks"

NEW_SLUG = "acct-1"


def _chunked(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def scan_legacy_users(users_table):
    resp = users_table.scan()
    items = resp.get("Items", [])
    while "LastEvaluatedKey" in resp:
        resp = users_table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    # Already-migrated rows have a linked_accounts list and no refresh_token
    # of their own - skip those so re-running this script is a no-op.
    return [i for i in items if i.get("refresh_token") and "linked_accounts" not in i]


def query_state_file_items(state_table, pk):
    resp = state_table.query(KeyConditionExpression=Key("pk").eq(pk))
    items = resp.get("Items", [])
    while "LastEvaluatedKey" in resp:
        resp = state_table.query(KeyConditionExpression=Key("pk").eq(pk), ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    return [i for i in items if i.get("sk", "").startswith("FILE#")]


def list_all_vectors(s3vectors):
    vectors = []
    next_token = None
    while True:
        kwargs = {
            "vectorBucketName": VECTOR_BUCKET,
            "indexName": VECTOR_INDEX,
            "returnData": True,
            "returnMetadata": True,
        }
        if next_token:
            kwargs["nextToken"] = next_token
        resp = s3vectors.list_vectors(**kwargs)
        vectors.extend(resp.get("vectors", []))
        next_token = resp.get("nextToken")
        if not next_token:
            break
    return vectors


def migrate_user(user_id, item, dynamodb, s3vectors, all_vectors, apply):
    new_account_id = f"{user_id}#{NEW_SLUG}"
    print(f"\n=== {user_id} ({item.get('email', '?')}) -> {new_account_id} ===")

    linked_item = {
        "user_id": user_id,
        "linked_account_id": NEW_SLUG,
        "refresh_token": item["refresh_token"],
        "google_email": item.get("email"),
        "root_folder_id": item.get("root_folder_id"),
        "files_indexed": item.get("files_indexed", 0),
        "linked_at": item.get("updated_at"),
    }
    print(f"  [linked_accounts] put {NEW_SLUG}: root_folder_id={linked_item['root_folder_id']!r}, files_indexed={linked_item['files_indexed']}")

    state_table = dynamodb.Table(STATE_TABLE)
    file_items = query_state_file_items(state_table, user_id)
    print(f"  [sync-state] {len(file_items)} FILE# item(s) to move: pk={user_id!r} -> pk={new_account_id!r}")

    matching_vectors = [v for v in all_vectors if v.get("metadata", {}).get("account_id") == user_id]
    print(f"  [vectors] {len(matching_vectors)} vector(s) to re-key: account_id={user_id!r} -> {new_account_id!r}")

    if not apply:
        return

    users_table = dynamodb.Table(USERS_TABLE)
    linked_accounts_table = dynamodb.Table(LINKED_ACCOUNTS_TABLE)

    linked_accounts_table.put_item(Item={k: v for k, v in linked_item.items() if v is not None})

    for old_item in file_items:
        new_item = dict(old_item)
        new_item["pk"] = new_account_id
        state_table.put_item(Item=new_item)
    for old_item in file_items:
        state_table.delete_item(Key={"pk": old_item["pk"], "sk": old_item["sk"]})

    if matching_vectors:
        put_batch = []
        for v in matching_vectors:
            new_key = v["key"].replace(f"{user_id}#", f"{new_account_id}#", 1)
            new_metadata = dict(v.get("metadata") or {})
            new_metadata["account_id"] = new_account_id
            put_batch.append({"key": new_key, "data": v["data"], "metadata": new_metadata})
        # New vectors are written and confirmed (all chunks) before any old
        # one is deleted, so a mid-run failure never leaves a file with zero
        # searchable vectors. PutVectors/DeleteVectors cap at 500 items/call.
        for chunk in _chunked(put_batch, 500):
            s3vectors.put_vectors(vectorBucketName=VECTOR_BUCKET, indexName=VECTOR_INDEX, vectors=chunk)
        old_keys = [v["key"] for v in matching_vectors]
        for chunk in _chunked(old_keys, 500):
            s3vectors.delete_vectors(vectorBucketName=VECTOR_BUCKET, indexName=VECTOR_INDEX, keys=chunk)

    users_table.update_item(
        Key={"user_id": user_id},
        UpdateExpression="SET linked_accounts = :la REMOVE refresh_token, root_folder_id",
        ExpressionAttributeValues={":la": [NEW_SLUG]},
    )
    print("  done.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Actually write changes (default: dry run, read-only)")
    args = parser.parse_args()

    dynamodb = boto3.resource("dynamodb", region_name=REGION)
    s3vectors = boto3.client("s3vectors", region_name=REGION)
    users_table = dynamodb.Table(USERS_TABLE)

    legacy = scan_legacy_users(users_table)
    if not legacy:
        print("No legacy (un-migrated) users found. Nothing to do.")
        return

    print(f"{'APPLY' if args.apply else 'DRY RUN'} - {len(legacy)} legacy user(s) found")
    all_vectors = list_all_vectors(s3vectors)
    print(f"({len(all_vectors)} total vectors currently in the index)")

    for item in legacy:
        migrate_user(item["user_id"], item, dynamodb, s3vectors, all_vectors, args.apply)

    if not args.apply:
        print("\nDry run only - no changes written. Re-run with --apply once Checkpoint A's terraform apply has run.")


if __name__ == "__main__":
    main()
