# Tracks two things in one table, distinguished by sort key prefix:
#   PK = account id,   SK = "CURSOR"          -> Drive changes.list pageToken
#   PK = account id,   SK = "FILE#<file_id>"  -> last modifiedTime/checksum + chunk ids
# On-demand billing: no idle cost, first 25GB storage is always free.
resource "aws_dynamodb_table" "state" {
  name         = "${var.project_name}-sync-state"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  range_key    = "sk"

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "sk"
    type = "S"
  }

  point_in_time_recovery {
    enabled = false # cheap by default; flip on if you want extra durability
  }
}


# Self-service multi-tenant user records: one item per Google account that
# has connected via the web OAuth flow (identity, refresh token, which Drive
# folder they asked to index, and indexing status/quota counters). Distinct
# from the sync-state table above, which still handles per-file cursors and
# is reused as-is for these users too - keyed by the same user_id.
resource "aws_dynamodb_table" "users" {
  name         = "${var.project_name}-users"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "user_id"

  attribute {
    name = "user_id"
    type = "S"
  }

  point_in_time_recovery {
    enabled = false
  }
}

# One row per Google Drive account a user has linked (multi-account
# self-service, up to 5 per user): PK = app user_id, SK = linked_account_id
# ("acct-1".."acct-5"). Holds that account's own refresh token, indexing
# scope, and progress - separate from `users` (session/identity) so a user
# can link several without the users table growing unbounded per-account
# attributes. S3 keys and vector metadata for a linked account's content are
# namespaced "<user_id>#<linked_account_id>" so two different users' acct-1
# never collide in the shared raw bucket / vector index.
resource "aws_dynamodb_table" "linked_accounts" {
  name         = "${var.project_name}-linked-accounts"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "user_id"
  range_key    = "linked_account_id"

  attribute {
    name = "user_id"
    type = "S"
  }

  attribute {
    name = "linked_account_id"
    type = "S"
  }

  point_in_time_recovery {
    enabled = false
  }
}
