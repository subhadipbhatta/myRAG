# Multi-account Google Drive RAG on AWS (serverless, <$5/month)

Start here:

1. `../gdrive-rag-aws-architecture.md` — architecture, cost model, diagram context.
2. `docs/google-oauth-setup.md` — one-time Google Cloud OAuth setup (do first).
3. `docs/runbook.md` — Terraform deploy, first backfill run, testing the query endpoint.

## Layout

```
terraform/    # all AWS infra (S3, S3 Vectors, DynamoDB, SQS, EventBridge, IAM, budget alert)
lambdas/
  sync/       # daily: pulls changed files from each Drive account into S3 + SQS
  process/    # per-file: extract text, chunk, embed (Bedrock Titan), index (S3 Vectors)
  query/      # on-demand: embed question, search, generate answer (Bedrock Claude Haiku), presign source links
docs/         # setup + deployment guides
```

## Configure before deploying

Edit `terraform/terraform.tfvars` (create it) with at least:

```hcl
google_account_ids = ["personal", "work", "family1", "family2", "family3"]
budget_alert_email = "you@example.com"
```

Then follow `docs/runbook.md`.
