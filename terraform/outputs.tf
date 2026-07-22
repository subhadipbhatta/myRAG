output "raw_bucket_name" {
  value = aws_s3_bucket.raw.bucket
}

output "vector_bucket_name" {
  value = aws_s3vectors_vector_bucket.main.vector_bucket_name
}

output "vector_index_name" {
  value = aws_s3vectors_index.chunks.index_name
}

output "state_table_name" {
  value = aws_dynamodb_table.state.name
}

output "process_queue_url" {
  value = aws_sqs_queue.process.id
}

output "sync_function_name" {
  value = aws_lambda_function.sync.function_name
}

output "query_function_url" {
  value       = aws_lambda_function_url.query.function_url
  description = "IAM-authenticated - see docs/runbook.md for how to call it (SigV4)."
}

output "ssm_prefix" {
  value       = local.ssm_prefix
  description = "Base path under which to store the OAuth client and each account's refresh token."
}

output "users_table_name" {
  value = aws_dynamodb_table.users.name
}

output "oauth_callback_url" {
  value = aws_lambda_function_url.oauth_callback.function_url
}

output "session_function_url" {
  value = aws_lambda_function_url.session.function_url
}
