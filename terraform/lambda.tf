# Each Lambda's dependencies are installed into a local build/ dir (with
# manylinux wheels targeted at the Lambda runtime) and then zipped. This
# means `terraform apply` alone builds and deploys the code - no separate
# packaging step - as long as `python3` and `pip` are on the machine running
# terraform.

locals {
  py_runtime = "python3.12"
}

# ---------------- sync ----------------
resource "null_resource" "sync_deps" {
  triggers = {
    requirements = filesha256("${path.module}/../lambdas/sync/requirements.txt")
    handler      = filesha256("${path.module}/../lambdas/sync/handler.py")
  }

  provisioner "local-exec" {
    command = <<-EOT
      rm -rf ${path.module}/../lambdas/sync/build
      mkdir -p ${path.module}/../lambdas/sync/build
      cp ${path.module}/../lambdas/sync/handler.py ${path.module}/../lambdas/sync/build/
      pip install -r ${path.module}/../lambdas/sync/requirements.txt \
        --platform manylinux2014_x86_64 --implementation cp --python-version 3.12 \
        --only-binary=:all: --target ${path.module}/../lambdas/sync/build
    EOT
  }
}

data "archive_file" "sync" {
  depends_on  = [null_resource.sync_deps]
  type        = "zip"
  source_dir  = "${path.module}/../lambdas/sync/build"
  output_path = "${path.module}/../lambdas/sync/build.zip"
}

resource "aws_cloudwatch_log_group" "sync" {
  name              = "/aws/lambda/${var.project_name}-sync"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "sync" {
  function_name    = "${var.project_name}-sync"
  role             = aws_iam_role.sync.arn
  handler          = "handler.lambda_handler"
  runtime          = local.py_runtime
  timeout          = 900
  memory_size      = 1024
  filename         = data.archive_file.sync.output_path
  source_code_hash = data.archive_file.sync.output_base64sha256

  environment {
    variables = {
      RAW_BUCKET       = aws_s3_bucket.raw.bucket
      PROCESS_QUEUE_URL = aws_sqs_queue.process.id
      STATE_TABLE      = aws_dynamodb_table.state.name
      SSM_PREFIX       = local.ssm_prefix
      ACCOUNT_IDS      = join(",", var.google_account_ids)
    }
  }

  depends_on = [aws_cloudwatch_log_group.sync]
}

# ---------------- process ----------------
resource "null_resource" "process_deps" {
  triggers = {
    requirements = filesha256("${path.module}/../lambdas/process/requirements.txt")
    handler      = filesha256("${path.module}/../lambdas/process/handler.py")
  }

  provisioner "local-exec" {
    command = <<-EOT
      rm -rf ${path.module}/../lambdas/process/build
      mkdir -p ${path.module}/../lambdas/process/build
      cp ${path.module}/../lambdas/process/handler.py ${path.module}/../lambdas/process/build/
      pip install -r ${path.module}/../lambdas/process/requirements.txt \
        --platform manylinux2014_x86_64 --implementation cp --python-version 3.12 \
        --only-binary=:all: --target ${path.module}/../lambdas/process/build
    EOT
  }
}

data "archive_file" "process" {
  depends_on  = [null_resource.process_deps]
  type        = "zip"
  source_dir  = "${path.module}/../lambdas/process/build"
  output_path = "${path.module}/../lambdas/process/build.zip"
}

resource "aws_cloudwatch_log_group" "process" {
  name              = "/aws/lambda/${var.project_name}-process"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "process" {
  function_name    = "${var.project_name}-process"
  role             = aws_iam_role.process.arn
  handler          = "handler.lambda_handler"
  runtime          = local.py_runtime
  timeout          = 280
  memory_size      = 1024
  filename         = data.archive_file.process.output_path
  source_code_hash = data.archive_file.process.output_base64sha256

  environment {
    variables = {
      RAW_BUCKET          = aws_s3_bucket.raw.bucket
      VECTOR_BUCKET       = aws_s3vectors_vector_bucket.main.vector_bucket_name
      VECTOR_INDEX        = aws_s3vectors_index.chunks.index_name
      STATE_TABLE         = aws_dynamodb_table.state.name
      EMBEDDING_MODEL_ID  = var.embedding_model_id
      EMBEDDING_DIMENSION = var.embedding_dimension
      CHUNK_SIZE_TOKENS   = var.chunk_size_tokens
      CHUNK_OVERLAP_TOKENS = var.chunk_overlap_tokens
    }
  }

  depends_on = [aws_cloudwatch_log_group.process]
}

# ---------------- query ----------------
resource "null_resource" "query_deps" {
  triggers = {
    requirements = filesha256("${path.module}/../lambdas/query/requirements.txt")
    handler      = filesha256("${path.module}/../lambdas/query/handler.py")
  }

  provisioner "local-exec" {
    command = <<-EOT
      rm -rf ${path.module}/../lambdas/query/build
      mkdir -p ${path.module}/../lambdas/query/build
      cp ${path.module}/../lambdas/query/handler.py ${path.module}/../lambdas/query/build/
      pip install -r ${path.module}/../lambdas/query/requirements.txt \
        --platform manylinux2014_x86_64 --implementation cp --python-version 3.12 \
        --only-binary=:all: --target ${path.module}/../lambdas/query/build
    EOT
  }
}

data "archive_file" "query" {
  depends_on  = [null_resource.query_deps]
  type        = "zip"
  source_dir  = "${path.module}/../lambdas/query/build"
  output_path = "${path.module}/../lambdas/query/build.zip"
}

resource "aws_cloudwatch_log_group" "query" {
  name              = "/aws/lambda/${var.project_name}-query"
  retention_in_days = var.log_retention_days
}

resource "aws_lambda_function" "query" {
  function_name    = "${var.project_name}-query"
  role             = aws_iam_role.query.arn
  handler          = "handler.lambda_handler"
  runtime          = local.py_runtime
  timeout          = 60
  memory_size      = 512
  filename         = data.archive_file.query.output_path
  source_code_hash = data.archive_file.query.output_base64sha256

  environment {
    variables = {
      RAW_BUCKET           = aws_s3_bucket.raw.bucket
      VECTOR_BUCKET        = aws_s3vectors_vector_bucket.main.vector_bucket_name
      VECTOR_INDEX         = aws_s3vectors_index.chunks.index_name
      EMBEDDING_MODEL_ID   = var.embedding_model_id
      GENERATION_MODEL_ID  = var.generation_model_id
      TOP_K                = var.top_k
      PRESIGNED_URL_EXPIRY = var.presigned_url_expiry_seconds
    }
  }

  depends_on = [aws_cloudwatch_log_group.query]
}

# Function URL instead of API Gateway - no per-request charge, and IAM auth
# keeps it from being a public, unmetered endpoint that a bot could hammer
# and run up your Bedrock bill. Invoke it with SigV4 (see docs/runbook.md).
resource "aws_lambda_function_url" "query" {
  function_name      = aws_lambda_function.query.function_name
  authorization_type = "AWS_IAM"
}
