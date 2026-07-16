# Deployment runbook

## Prerequisites

- AWS account with an IAM principal that can create S3, S3 Vectors, Lambda,
  SQS, DynamoDB, IAM, EventBridge Scheduler, and Budgets resources.
- **Bedrock model access enabled** for `amazon.titan-embed-text-v2:0` and
  the Claude Haiku model in your chosen region (Bedrock → Model access in
  the console — this is a one-click enable per model, not automatic).
- Terraform >= 1.7, Python 3.12 + pip, and the AWS CLI configured
  (`aws configure` or `AWS_PROFILE`).
- A region where both Bedrock and S3 Vectors are available (this repo
  defaults to `us-east-1`).

## 1. Google OAuth (do this first)

Follow `docs/google-oauth-setup.md` to create the OAuth client and get a
refresh token per Drive account, storing everything in SSM. The Lambdas
will fail on first run if these parameters don't exist yet.

## 2. Configure Terraform variables

Create `terraform/terraform.tfvars`:

```hcl
google_account_ids  = ["personal", "work", "family1", "family2", "family3"]
budget_alert_email  = "you@example.com"   # optional but recommended
```

Adjust `aws_region`, `sync_schedule_expression`, chunk sizes, etc. in the
same file if you want to override the defaults in `variables.tf`.

## 3. Deploy

```bash
cd terraform
terraform init
terraform plan    # review before applying
terraform apply
```

This builds each Lambda's dependency package locally (via `pip install
--platform manylinux2014_x86_64 ...`) and zips it, so no separate CI step is
needed. If `pip install` fails building a wheel for your OS, run the
packaging step inside a `public.ecr.aws/sam/build-python3.12` Docker
container instead, or add `--python-version 3.12` compatible wheels
manually — this is the one part of the pipeline most likely to need
tweaking on first run.

## 4. First sync (backfill)

The daily schedule runs at 07:00 UTC by default. To kick off the initial
backfill immediately rather than waiting:

```bash
aws lambda invoke --function-name gdrive-rag-sync /tmp/out.json
cat /tmp/out.json
```

Watch progress in CloudWatch Logs (`/aws/lambda/gdrive-rag-sync` and
`/aws/lambda/gdrive-rag-process`). For 5 accounts with a few GB of docs,
expect this to take a few minutes and cost roughly $5–$20 in one-time
embedding charges (see the architecture doc) — after this it's incremental
only.

## 5. Test the query endpoint

The Function URL requires SigV4-signed requests (`AWS_IAM` auth), so a bare
`curl` won't work. Easiest test, using Python + boto3's request signer:

```python
import boto3, requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

url = "<query_function_url from terraform output>"
region = "us-east-1"
body = '{"question": "What did we decide about the Q3 budget?"}'

session = boto3.Session()
creds = session.get_credentials().get_frozen_credentials()
request = AWSRequest(method="POST", url=url, data=body,
                      headers={"content-type": "application/json"})
SigV4Auth(creds, "lambda", region).add_auth(request)

resp = requests.post(url, data=body, headers=dict(request.headers))
print(resp.status_code, resp.json())
```

A working response looks like:

```json
{
  "answer": "... grounded answer with [1][2] citations ...",
  "sources": [
    {"file_name": "Q3 Budget.gdoc", "account_id": "work",
     "web_view_link": "https://drive.google.com/...",
     "download_url": "https://gdrive-rag-raw-xxxx.s3.amazonaws.com/...(presigned)..."}
  ]
}
```

## 6. Confirm cost is on track

- **Budgets**: if you set `budget_alert_email`, you'll get an email at 80%
  actual / 100% forecasted spend against the $5 monthly cap.
- **Cost Explorer**: filter by tag or resource name prefix (`gdrive-rag-*`)
  after a few days to sanity-check against the estimates in
  `gdrive-rag-aws-architecture.md`.
- The single biggest thing to watch: if Bedrock embedding costs are much
  higher than expected, check CloudWatch Logs for the process Lambda — it
  probably means dedup isn't working (files being re-embedded even though
  they haven't changed), which would point at a bug in the
  `_already_current` check in `lambdas/sync/handler.py`.

## 7. Ongoing operation

- Daily sync runs automatically via EventBridge Scheduler.
- To add/remove an account: update `google_account_ids` in
  `terraform.tfvars`, add/remove its SSM refresh-token parameter, re-run
  `terraform apply`.
- To change chunk size, model, or schedule: edit `terraform.tfvars`,
  `terraform apply` (this only affects newly processed files, not a full
  re-embed — bump chunk size only if you're comfortable with a one-time
  re-embedding cost to apply it retroactively).

## Known rough edges (v1, flagged deliberately rather than hidden)

- **S3 Vectors Terraform resources are very new.** Verify
  `aws_s3vectors_vector_bucket` / `aws_s3vectors_index` argument names
  against the current provider docs before `apply` — the schema in
  `terraform/s3vectors.tf` matches what's documented as of when this was
  written, but this is a fast-moving part of the AWS provider.
- **PDF/DOCX/XLSX parsing is best-effort.** Scanned (image-only) PDFs won't
  extract any text (no OCR step in this v1) — they'll just get skipped
  (logged as "no extractable text").
- **OAuth app in "Testing" mode** limits you to 100 test users and refresh
  tokens can lapse after long inactivity — fine for 5 personal accounts,
  but worth knowing about.
