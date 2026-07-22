# Shared HMAC signing key for session tokens issued after Google OAuth login.
# Used by the oauth-callback Lambda (issues tokens) and the session + query
# Lambdas (verify tokens) to prove which user_id a browser request is allowed
# to act as, without re-running the OAuth dance on every request.
resource "random_password" "session_signing_key" {
  length  = 48
  special = false
}
