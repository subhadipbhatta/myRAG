variable "project_name" {
  description = "Short name used as a prefix for all resources."
  type        = string
  default     = "gdrive-rag"
}

variable "aws_region" {
  description = "AWS region to deploy into. Must be a region where Bedrock (Titan Embed v2 + Claude Haiku) and S3 Vectors are available."
  type        = string
  default     = "us-east-1"
}

variable "google_account_ids" {
  description = <<-EOT
    Short identifiers for each connected Google Drive account, e.g. ["personal", "work", "family"].
    Used as the suffix for SSM parameter names: /{project_name}/accounts/{id}/refresh-token
    Up to ~10 is the sizing assumption; 5 is comfortably within budget.
  EOT
  type    = list(string)
  default = ["account1", "account2", "account3", "account4", "account5"]
}

variable "embedding_model_id" {
  description = "Bedrock model id for embeddings."
  type        = string
  default     = "amazon.titan-embed-text-v2:0"
}

variable "embedding_dimension" {
  description = "Vector dimension used for both S3 Vectors index and Titan Embed v2 output. Titan v2 supports 256, 512, or 1024."
  type        = number
  default     = 1024
}

variable "generation_model_id" {
  description = "Bedrock model id used to generate the final answer."
  type        = string
  default     = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
}

variable "chunk_size_tokens" {
  description = "Approximate target chunk size, in tokens, when splitting extracted document text."
  type        = number
  default     = 500
}

variable "chunk_overlap_tokens" {
  description = "Token overlap between consecutive chunks."
  type        = number
  default     = 75
}

variable "sync_schedule_expression" {
  description = "EventBridge Scheduler cron/rate expression for the daily sync job."
  type        = string
  default     = "cron(0 7 * * ? *)" # 07:00 UTC daily
}

variable "raw_bucket_ia_transition_days" {
  description = "Days before raw files transition from S3 Standard to Standard-IA."
  type        = number
  default     = 30
}

variable "log_retention_days" {
  description = "CloudWatch Logs retention for all Lambda functions."
  type        = number
  default     = 14
}

variable "presigned_url_expiry_seconds" {
  description = "How long a presigned S3 download link for a cited source file stays valid."
  type        = number
  default     = 900
}

variable "top_k" {
  description = "Number of chunks retrieved per query."
  type        = number
  default     = 8
}

variable "max_files_per_user" {
  description = "Hard cap on files indexed per self-service user, independent of the existing per-file caps. Bounds worst-case cost from any single new sign-up."
  type        = number
  default     = 300
}

variable "max_chunks_per_user" {
  description = "Hard cap on total embedded chunks per self-service user's whole index."
  type        = number
  default     = 2000
}

variable "max_linked_accounts" {
  description = "Max number of Google Drive accounts a single self-service user may link for combined indexing/search."
  type        = number
  default     = 5
}

variable "session_token_ttl_seconds" {
  description = "How long a session token issued after Google login stays valid before the user must re-authenticate."
  type        = number
  default     = 86400
}

variable "oauth_redirect_uri" {
  description = "The oauth-callback Lambda's own Function URL, registered as the authorized redirect URI in Google Cloud. Unknown until after first deploy - leave blank initially, then set and re-apply once known."
  type        = string
  default     = ""
}

variable "chat_page_url" {
  description = "Where the browser gets redirected after login (the chat page). Must be http(s), not file:// - serve it via a local static server for testing."
  type        = string
  default     = "http://localhost:8000/chat.html"
}
