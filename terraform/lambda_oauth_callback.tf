# OAuth callback: Google redirects the browser here after consent. Pure
# stdlib + boto3, so no pip install step is needed for this one function -
# just zip the handler directly.
data "archive_file" "oauth_callback" {
  type        = "zip"
  source_file = "${path.module}/../lambdas/oauth_callback/handler.py"
  output_path = "${path.module}/../lambdas/oauth_callback/build.zip"
}

resource "aws_cloudwatch_log_group" "oauth_callback" {
  name              = "/aws/lambda/${var.project_name}-oauth-callback"
  retention_in_days = var.log_retention_days
}

resource "aws_iam_role" "oauth_callback" {
  name               = "${var.project_name}-oauth-callback"
  assume_role_policy = data.aws_iam_policy_document.lambda_assume.json
}

data "aws_iam_policy_document" "oauth_callback" {
  statement {
    sid       = "ReadOAuthWebClientSecret"
    actions   = ["ssm:GetParameter", "ssm:GetParameters"]
    resources = ["arn:aws:ssm:${local.region}:${local.account_id}:parameter${local.ssm_prefix}/oauth-web/*"]
  }
  statement {
    sid       = "UpsertUserRecord"
    actions   = ["dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:UpdateItem"]
    resources = [aws_dynamodb_table.users.arn]
  }
  statement {
    sid       = "LinkedAccounts"
    actions   = ["dynamodb:PutItem", "dynamodb:Query"]
    resources = [aws_dynamodb_table.linked_accounts.arn]
  }
  statement {
    sid       = "Logs"
    actions   = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["arn:aws:logs:${local.region}:${local.account_id}:log-group:/aws/lambda/${var.project_name}-oauth-callback*"]
  }
}

resource "aws_iam_role_policy" "oauth_callback" {
  name   = "${var.project_name}-oauth-callback"
  role   = aws_iam_role.oauth_callback.id
  policy = data.aws_iam_policy_document.oauth_callback.json
}

resource "aws_lambda_function" "oauth_callback" {
  function_name    = "${var.project_name}-oauth-callback"
  role             = aws_iam_role.oauth_callback.arn
  handler          = "handler.lambda_handler"
  runtime          = local.py_runtime
  timeout          = 30
  memory_size      = 256
  filename         = data.archive_file.oauth_callback.output_path
  source_code_hash = data.archive_file.oauth_callback.output_base64sha256

  environment {
    variables = {
      USERS_TABLE            = aws_dynamodb_table.users.name
      LINKED_ACCOUNTS_TABLE  = aws_dynamodb_table.linked_accounts.name
      SSM_PREFIX             = local.ssm_prefix
      SESSION_SIGNING_KEY    = random_password.session_signing_key.result
      SESSION_TOKEN_TTL_SECS = var.session_token_ttl_seconds
      CHAT_PAGE_URL          = var.chat_page_url
      OAUTH_REDIRECT_URI     = var.oauth_redirect_uri
      MAX_LINKED_ACCOUNTS    = var.max_linked_accounts
    }
  }

  depends_on = [aws_cloudwatch_log_group.oauth_callback]
}

resource "aws_lambda_function_url" "oauth_callback" {
  function_name      = aws_lambda_function.oauth_callback.function_name
  authorization_type = "NONE" # Google redirects the browser here directly - nothing to SigV4-sign
}

resource "aws_lambda_permission" "oauth_callback_public" {
  statement_id           = "AllowPublicFunctionUrlInvoke"
  action                 = "lambda:InvokeFunctionUrl"
  function_name          = aws_lambda_function.oauth_callback.function_name
  principal              = "*"
  function_url_auth_type = "NONE"
}

resource "aws_lambda_permission" "oauth_callback_invoke_function" {
  statement_id             = "AllowPublicInvokeFunction"
  action                   = "lambda:InvokeFunction"
  function_name            = aws_lambda_function.oauth_callback.function_name
  principal                = "*"
  invoked_via_function_url = true
}
