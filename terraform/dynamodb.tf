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
