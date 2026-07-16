# Architecture: Multi-Account Google Drive RAG on AWS Serverless

## Overview

This system indexes the contents of several personal Google Drive accounts into a single searchable knowledge base, and answers natural-language questions over that content using retrieval-augmented generation (RAG). It is built entirely from serverless, pay-per-use AWS services so that idle cost is near zero and spend scales with actual usage (file changes and queries), not with the size of the corpus sitting at rest.

The design supports an arbitrary number of source Google Drive accounts (5 in the current deployment, sized comfortably up to ~10). Each account is referred to internally by a short label (e.g. `account-a`, `account-b`, ...) rather than by an email address — account identity is just a partition key used to keep each account's sync state, files, and vectors logically separated within shared infrastructure.

## Goals / design constraints

- No standing compute or database cluster — every component is either request-billed or has a genuine pay-per-use pricing model.
- Cost should track *edit volume* (new/changed files) after the initial backfill, not total corpus size.
- Each account authenticates independently via OAuth (personal Gmail accounts do not support domain-wide delegation, which only works for Google Workspace).
- Query access is authenticated (no open public endpoint) without paying for an API Gateway.
- Hard ceilings exist at multiple layers so that unexpected input (e.g. unusually large or numerous files) cannot translate into unbounded spend.

## Components

| Component | Role |
|---|---|
| **S3 (raw bucket)** | Landing zone for downloaded/exported Drive files, before text extraction. Private, SSE-encrypted, lifecycle-transitioned to Standard-IA after 30 days. |
| **S3 Vectors** | Purpose-built vector store (pay-per-use, no cluster, no per-hour minimum). Holds one embedding per document chunk plus metadata (source account, file name, link back to the original file). |
| **DynamoDB (state table)** | Tracks per-account sync cursors and per-file state (checksum, modified time, and the vector keys currently indexed for that file), so re-syncs are incremental and idempotent. |
| **SQS (+ DLQ)** | Decouples "file changed" events (produced by the sync Lambda) from the actual embedding work (consumed by the process Lambda). The dead-letter queue catches files that fail processing repeatedly, without blocking the rest of the queue. |
| **Lambda — sync** | Runs on a schedule. For each account: lists Drive changes since the last cursor (or does a full listing on first run), filters out unsupported/oversized files, downloads the rest into the raw S3 bucket, and enqueues a processing message. |
| **Lambda — process** | Triggered by SQS. Extracts text from a supported file, chunks it, embeds each chunk (Bedrock Titan Embed v2), and upserts the vectors into S3 Vectors. Deletes stale vectors for files that were removed or changed. |
| **Lambda — query** | Triggered by an IAM-authenticated Function URL. Embeds the incoming question, retrieves the top-K nearest chunks from S3 Vectors, and asks a generation model (via Bedrock) to answer using only that retrieved context, citing sources. |
| **EventBridge Scheduler** | Invokes the sync Lambda on a daily cadence. |
| **Bedrock** | Two models: an embedding model (Amazon Titan Embed Text v2) and a generation model (Anthropic Claude Haiku, invoked through a Bedrock **inference profile** rather than a bare foundation-model ID — see Notes below). |
| **SSM Parameter Store** | Holds the shared OAuth client credentials and each account's refresh token. Chosen over Secrets Manager to avoid its per-secret monthly charge. |
| **Lambda Function URL (AWS_IAM auth)** | Exposes the query Lambda over HTTPS without API Gateway's per-request cost, while still requiring a signed (SigV4) request — not a public, unmetered endpoint. |
| **Budgets** | A monthly cost budget with alert thresholds, so spend anomalies surface quickly rather than being discovered at month's end. |

## Data flow

**Daily sync (scheduled):**

```
EventBridge Scheduler
      │  (daily, e.g. 07:00 UTC)
      ▼
Sync Lambda ──▶ for each account:
      │             1. read cursor from DynamoDB
      │             2. list new/changed/deleted files since cursor
      │             3. skip unsupported file types and oversized files
      │             4. download supported files → S3 (raw bucket)
      │             5. enqueue one message per file → SQS
      │             6. write new cursor → DynamoDB
      ▼
   SQS queue
      │
      ▼
Process Lambda (per message) ──▶ 1. read file from S3
      │                          2. extract text (type-specific parser)
      │                          3. chunk text
      │                          4. embed each chunk (Bedrock Titan)
      │                          5. upsert vectors → S3 Vectors
      │                          6. update file state → DynamoDB
      ▼
  (failures after retries land in the DLQ for inspection)
```

**Query (on demand):**

```
Client ──(SigV4-signed HTTPS POST, {"question": "..."})──▶ Lambda Function URL
                                                                  │
                                                                  ▼
                                                          Query Lambda:
                                                          1. embed the question
                                                          2. query S3 Vectors for top-K chunks
                                                          3. ask generation model to answer
                                                             using only that context, citing sources
                                                          4. return {"answer", "sources": [...]}
```

## Cost-safety design (defense in depth)

The single biggest operational risk in a pipeline like this is a runaway embedding bill: if unsupported binary content (images, video, etc.) is ever mistaken for text, naive chunking can turn one file into thousands of embedding calls. This design applies independent caps at every layer so that no single bug can produce unbounded spend:

1. **Sync layer** — a file-type allowlist (documents/spreadsheets/text only) and a hard file-size cap. Anything else is skipped before it's ever downloaded.
2. **Process layer** — a second, independent content-type allowlist (defense in depth, in case something slips past sync), a cap on extracted character count per file, and a hard ceiling on chunks embedded per file, regardless of how much text a document contains.
3. **Budget alerts** — a monthly Budget resource with actual- and forecasted-spend thresholds, so a regression surfaces as an email alert within hours, not at the next invoice.

All writes (S3 objects, DynamoDB items, S3 Vectors upserts) are keyed by a stable identifier and are idempotent, so retries, duplicate messages, or re-running a sync never produce duplicate cost or duplicate data — they simply overwrite.

## Security notes

- Each Lambda has its own least-privilege IAM role (sync can write raw files and enqueue; process can read raw files, call the embedding model, and write vectors; query can call both Bedrock models and read vectors, plus generate short-lived presigned URLs for source files).
- The raw S3 bucket blocks all public access and uses default (AWS-managed key) encryption.
- OAuth credentials and refresh tokens live only in SSM Parameter Store, scoped by IAM path, never in code or Terraform state variables.
- The query endpoint requires a valid SigV4-signed request (AWS_IAM auth on the Function URL) — there is no public, anonymous entry point.

## Known limitations

- Scanned or encrypted PDFs that a text-extraction library cannot parse are safely skipped (logged, not indexed) rather than causing an error — a soft failure, not a hard requirement to fix.
- Bedrock's newer generation models are invoked through a regional **inference profile** id (e.g. `us.<provider>.<model>`) rather than a bare on-demand foundation-model id — some current-generation models reject direct on-demand invocation and require this. IAM policies must grant `bedrock:InvokeModel` on both the inference profile ARN and the underlying foundation-model ARN(s) it routes to.
- `s3vectors:QueryVectors` requires the caller to also hold `s3vectors:GetVectors` — granting only `QueryVectors` produces an `AccessDeniedException` at call time even though it looks sufficient from the action name alone.
