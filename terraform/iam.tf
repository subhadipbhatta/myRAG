data "aws_caller_identity" "current" {}
data "aws_region" "current" {}

locals {
  account_id = data.aws_caller_identity.current.account_id
  region     = data.aws_region.current.region

  # Bedrock model ARNs (foundation models are referenced by id, not a
  # resource you own - the ARN pattern below is what IAM expects).
  embedding_model_arn  = "arn:aws:bedrock:${local.region}::foundation-model/${var.embedding_model_id}"
  # generation_model_id is now a Bedrock inference profile id (e.g. "us.anthropic...") -
  # newer Anthropic models require invocation via an inference profile, not the bare
  # foundation-model id, so permission is needed on both the profile ARN and the
  # underlying foundation-model ARN(s) it routes to.
  generation_inference_profile_arn = "arn:aws:bedrock:${local.region}:${local.account_id}:inference-profile/${var.generation_model_id}"
  generation_foundation_model_arn  = "arn:aws:bedrock:*::foundation-model/${trimprefix(var.generation_model_id, "us.")}"

  ssm_prefix = "/${var.project_name}"
}

# ---------- assume role policy shared by all 3 Lambdas ----------
data "aws_iam_policy_document" "lambda_assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

# ================= sync Lambda =================
resource "aws_iam_role" "sync" {
  name               = "${var.project_name}-sync"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "sync" {
  statement {
    sid     = "ReadOAuthSecrets"
    actions = ["ssm:GetParameter", "ssm:GetParameters"]
    resources = [
      "arn:aws:ssm:${local.region}:${local.account_id}:parameter${local.ssm_prefix}/oauth/*",
      "arn:aws:ssm:${local.region}:${local.account_id}:parameter${local.ssm_prefix}/oauth-web/*",
      "arn:aws:ssm:${local.region}:${local.account_id}:parameter${local.ssm_prefix}/accounts/*",
    ]
  }
  statement {
    sid       = "OnDemandUserRecords"
    actions   = ["dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.users.arn]
  }
  statement {
    sid       = "LinkedAccountsRead"
    actions   = ["dynamodb:Query", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.linked_accounts.arn]
  }
  statement {
    sid       = "WriteRawFiles"
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.raw.arn}/*"]
  }
  statement {
    sid       = "QueueProcessing"
    actions   = ["sqs:SendMessage"]
    resources = [aws_sqs_queue.process.arn]
  }
  statement {
    sid       = "SyncState"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.state.arn]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:${local.region}:${local.account_id}:log-group:/aws/lambda/${var.project_name}-sync*"]
  }
}

resource "aws_iam_role_policy" "sync" {
  name   = "${var.project_name}-sync"
  role   = aws_iam_role.sync.id
  policy = data.aws_iam_policy_document.sync.json
}

# ================= process Lambda =================
resource "aws_iam_role" "process" {
  name               = "${var.project_name}-process"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "process" {
  statement {
    sid       = "ReadRawFiles"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.raw.arn}/*"]
  }
  statement {
    sid       = "ConsumeQueue"
    actions   = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"]
    resources = [aws_sqs_queue.process.arn]
  }
  statement {
    sid       = "Embed"
    actions   = ["bedrock:InvokeModel"]
    resources = [local.embedding_model_arn]
  }
  statement {
    sid = "VectorIndexWrite"
    actions = [
      "s3vectors:PutVectors",
      "s3vectors:DeleteVectors",
      "s3vectors:GetIndex",
    ]
    resources = [aws_s3vectors_index.chunks.index_arn]
  }
  statement {
    sid       = "SyncState"
    actions   = ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.state.arn]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:${local.region}:${local.account_id}:log-group:/aws/lambda/${var.project_name}-process*"]
  }
}

resource "aws_iam_role_policy" "process" {
  name   = "${var.project_name}-process"
  role   = aws_iam_role.process.id
  policy = data.aws_iam_policy_document.process.json
}

resource "aws_lambda_event_source_mapping" "process_from_sqs" {
  event_source_arn = aws_sqs_queue.process.arn
  function_name    = aws_lambda_function.process.arn
  batch_size       = 5
}

# ================= query Lambda =================
resource "aws_iam_role" "query" {
  name               = "${var.project_name}-query"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "query" {
  statement {
    sid       = "EmbedAndGenerate"
    actions   = ["bedrock:InvokeModel"]
    resources = [
      local.embedding_model_arn,
      local.generation_inference_profile_arn,
      local.generation_foundation_model_arn,
    ]
  }
  statement {
    sid       = "VectorIndexRead"
    actions   = ["s3vectors:QueryVectors", "s3vectors:GetVectors", "s3vectors:GetIndex"]
    resources = [aws_s3vectors_index.chunks.index_arn]
  }
  statement {
    sid       = "LinkedAccountsRead"
    actions   = ["dynamodb:Query"]
    resources = [aws_dynamodb_table.linked_accounts.arn]
  }
  statement {
    sid       = "PresignSourceFiles"
    actions   = ["s3:GetObject"]
    resources = ["${aws_s3_bucket.raw.arn}/*"]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:${local.region}:${local.account_id}:log-group:/aws/lambda/${var.project_name}-query*"]
  }
}

resource "aws_iam_role_policy" "query" {
  name   = "${var.project_name}-query"
  role   = aws_iam_role.query.id
  policy = data.aws_iam_policy_document.query.json
}
