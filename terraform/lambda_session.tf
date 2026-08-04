# Session Lambda: start-index + status, gated by the signed session token.
# Stdlib + boto3 only, so no pip install step needed.
data "archive_file" "session" {
  type        = "zip"
  source_file = "${path.module}/../lambdas/session/handler.py"
  output_path = "${path.module}/../lambdas/session/build.zip"
}

resource "aws_cloudwatch_log_group" "session" {
  name              = "/aws/lambda/${var.project_name}-session"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "session" {
  name               = "${var.project_name}-session"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "session" {
  statement {
    sid       = "UserRecord"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.users.arn]
  }
  statement {
    sid       = "LinkedAccounts"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.linked_accounts.arn]
  }
  statement {
    sid       = "InvokeSyncOnDemand"
    actions   = ["lambda:InvokeFunction"]
    resources = [aws_lambda_function.sync.arn]
  }
  # Unlink (DELETE /accounts/{id}) purges everything indexed for that one
  # account: its sync-state rows, its vectors, and its raw S3 objects.
  statement {
    sid       = "UnlinkSyncState"
    actions   = ["dynamodb:Query", "dynamodb:DeleteItem"]
    resources = [aws_dynamodb_table.state.arn]
  }
  statement {
    sid       = "UnlinkVectors"
    actions   = ["s3vectors:ListVectors", "s3vectors:DeleteVectors", "s3vectors:GetIndex"]
    resources = [aws_s3vectors_index.chunks.index_arn]
  }
  statement {
    sid       = "UnlinkRawFiles"
    actions   = ["s3:ListBucket"]
    resources = [aws_s3_bucket.raw.arn]
  }
  statement {
    sid       = "UnlinkRawFileObjects"
    actions   = ["s3:DeleteObject"]
    resources = ["${aws_s3_bucket.raw.arn}/*"]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:${local.region}:${local.account_id}:log-group:/aws/lambda/${var.project_name}-session*"]
  }
}

resource "aws_iam_role_policy" "session" {
  name   = "${var.project_name}-session"
  role   = aws_iam_role.session.id
  policy = data.aws_iam_policy_document.session.json
}

resource "aws_lambda_function" "session" {
  function_name    = "${var.project_name}-session"
  role             = aws_iam_role.session.arn
  handler          = "handler.lambda_handler"
  runtime          = local.py_runtime
  timeout          = 60 # was 30s; unlink lists+deletes vectors synchronously, same order of work as query's timeout
  memory_size      = 256
  filename         = data.archive_file.session.output_path
  source_code_hash = data.archive_file.session.output_base64sha256

  environment {
    variables = {
      USERS_TABLE           = aws_dynamodb_table.users.name
      LINKED_ACCOUNTS_TABLE = aws_dynamodb_table.linked_accounts.name
      STATE_TABLE           = aws_dynamodb_table.state.name
      RAW_BUCKET            = aws_s3_bucket.raw.bucket
      VECTOR_BUCKET         = aws_s3vectors_vector_bucket.main.vector_bucket_name
      VECTOR_INDEX          = aws_s3vectors_index.chunks.index_name
      SESSION_SIGNING_KEY   = random_password.session_signing_key.result
      SYNC_FUNCTION_NAME    = aws_lambda_function.sync.function_name
      MAX_FILES_PER_USER    = var.max_files_per_user
      MAX_LINKED_ACCOUNTS   = var.max_linked_accounts
    }
  }

  depends_on = [aws_cloudwatch_log_group.session]
}

resource "aws_lambda_function_url" "session" {
  function_name      = aws_lambda_function.session.function_name
  authorization_type = "NONE"

  cors {
    allow_origins = ["*"]
    allow_methods = ["GET", "POST", "DELETE"]
    allow_headers = ["content-type", "x-session-token"]
    max_age       = 300
  }
}

resource "aws_lambda_permission" "session_url_public" {
  statement_id           = "AllowPublicFunctionUrlInvoke"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.session.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "session_invoke_function" {
  statement_id             = "AllowPublicInvokeFunction"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.session.function_name
  principal                = "*"
  invoked_via_function_url = true
}
