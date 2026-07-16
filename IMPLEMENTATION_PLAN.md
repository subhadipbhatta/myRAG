# Implementation Plan: Multi-Account Google Drive RAG on AWS Serverless

This is a step-by-step deployment plan, written from an actual end-to-end deployment. Google account identities are abstracted to generic labels (`account-a` … `account-e`) throughout — swap in your own labels and count.

## Prerequisites

- An AWS account with permission to create IAM roles/policies, Lambda, S3, S3 Vectors, DynamoDB, SQS, EventBridge Scheduler, Bedrock, SSM, and Budgets resources.
- Terraform >= 1.5, with the AWS provider pinned to >= 6.24.0 (required for S3 Vectors resource support, which is a recent addition).
- AWS CLI v2, configured with credentials for the account above.
- Python 3.12 locally (used both to package Lambda dependencies during `terraform apply`, and to run a one-time OAuth helper script).
- One Google Cloud project, and one Google account per Drive you want to index (these do not need to be Workspace accounts — this design explicitly supports personal Gmail accounts).

## Step 1 — Install and verify local tooling

```bash
terraform -v
aws --version
python3.12 --version
```

Confirm all three resolve before continuing. On macOS, Python package installs may hit PEP 668's "externally managed environment" restriction — either use a virtualenv (`python3.12 -m venv venv && source venv/bin/activate`) for any standalone scripts, or pass `--break-system-packages` to `pip install` for anything Terraform's build step runs on your behalf.

## Step 2 — AWS account setup

1. Configure AWS CLI credentials (`aws configure`), ideally for a dedicated IAM user created for this project rather than root.
2. Request/enable model access for the two Bedrock models used (an embedding model and a generation model) in the target region — Bedrock model access is opt-in per account/region.
3. Confirm identity: `aws sts get-caller-identity`.
4. Decide on a monthly budget cap up front and an alert email — this gets wired into Terraform (`aws_budgets_budget`) later, but deciding the number now shapes model/config choices (chunk size, top-K, schedule frequency).

## Step 3 — Google Cloud OAuth client

1. Create (or reuse) a Google Cloud project.
2. In the Google Auth Platform console, configure the OAuth consent/branding screen, and add each Google account you intend to index as a **test user** (this avoids needing app verification for personal use).
3. Create a single OAuth **client** (Desktop app type) — this one client is shared across all accounts; only the per-account consent grant (and resulting refresh token) differs.
4. Note the client ID and client secret.

## Step 4 — Obtain a refresh token per account

For each account you're indexing:

1. Run the provided one-time helper script (`get_refresh_token.py`) with the OAuth client ID/secret as environment variables. It opens a browser consent flow using `google_auth_oauthlib`.
2. Complete the consent screen while signed into that specific Google account.
3. Store the resulting refresh token in SSM Parameter Store, e.g.:
   ```bash
   aws ssm put-parameter \
     --name "/<project>/accounts/<account-label>/refresh-token" \
     --type SecureString \
     --value "<refresh-token>"
   ```
4. Repeat once per account. Also store the shared OAuth client ID/secret once under `/<project>/oauth/`.
5. Verify all expected parameters exist: `aws ssm get-parameters-by-path --path "/<project>" --recursive`.

## Step 5 — Deploy infrastructure

1. Set the list of account labels (e.g. `["account-a","account-b","account-c","account-d","account-e"]`) as a Terraform variable — either via a `.tfvars` file or `-var`.
2. `terraform init`
3. `terraform validate`
4. `terraform plan -out=tfplan` — review the resource count carefully before applying.
5. `terraform apply "tfplan"`

Terraform packages each Lambda's dependencies locally (via `pip install --platform manylinux2014_x86_64 ...`) as part of `apply` — no separate build/package step is needed, but it does mean `apply` takes longer than a typical plan-only Terraform project.

## Step 6 — First backfill sync

The first sync run for any account has no cursor yet, so it does a full listing and downloads everything that passes the file-type/size filters — this is the most expensive single run you'll ever see, and worth watching closely rather than letting it run unattended:

```bash
aws lambda invoke --function-name <project>-sync --invocation-type Event --region <region> /dev/stdout
aws logs tail /aws/lambda/<project>-sync --region <region> --since 15m --follow
```

Watch for:
- Per-account "no cursor — running full backfill listing" lines (expected on first run).
- Any `Skipping <file> — ... exceeds cap` lines — this is the size/type filter working as intended, not an error.
- A final `Sync summary: {...}` line and a `REPORT` line — this means the invocation completed; note the `Duration` and `Max Memory Used` against your configured Lambda timeout/memory as headroom.

Sync only *enqueues* work — confirm the process Lambda has actually drained the queue before considering the backfill done:

```bash
aws sqs get-queue-attributes --queue-url <process-queue-url> \
  --attribute-names ApproximateNumberOfMessages ApproximateNumberOfMessagesNotVisible --region <region>
```

Both should read `0` once processing has caught up.

## Step 7 — Test the query endpoint

The query Lambda sits behind a Function URL with `AWS_IAM` authorization — this means every request must be SigV4-signed; a plain `curl` will get a 403. Sign requests with your own AWS credentials via a short boto3 script (avoids third-party signing tool version quirks):

```python
import json, boto3, requests
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

URL = "<query_function_url output>"
REGION = "<region>"

body = json.dumps({"question": "..."})
creds = boto3.Session().get_credentials().get_frozen_credentials()
req = AWSRequest(method="POST", url=URL, data=body, headers={"Content-Type": "application/json"})
SigV4Auth(creds, "lambda", REGION).add_auth(req)

resp = requests.post(URL, headers=dict(req.headers), data=body)
print(resp.status_code)
print(json.dumps(resp.json(), indent=2))
```

A working response looks like:
```json
{
  "answer": "...",
  "sources": [
    {"file_name": "...", "account_id": "...", "web_view_link": "...", "download_url": "..."}
  ]
}
```

## Step 8 — Cost / budget check-in

```bash
aws budgets describe-budgets --account-id <account-id> --region <region> \
  --query 'Budgets[].{Name:BudgetName,Limit:BudgetLimit.Amount,ActualSpend:CalculatedSpend.ActualSpend.Amount,ForecastedSpend:CalculatedSpend.ForecastedSpend.Amount}' \
  --output table
```

For a finer-grained view (isolating a single day's spend by service, useful right after a backfill or an incident):

```bash
aws ce get-cost-and-usage \
  --time-period Start=<YYYY-MM-DD>,End=<YYYY-MM-DD+1> \
  --granularity DAILY --metrics UnblendedCost \
  --group-by Type=DIMENSION,Key=SERVICE --region <region> --output table
```

Expect a one-time bump from the initial backfill; ongoing daily cost should be small, since sync only re-embeds *changed* files after the first run.

---

## Appendix: issues actually encountered, and their fixes

These came up during a real deployment and are worth checking for even if you don't hit them in the same order.

- **Sync Lambda `Runtime.OutOfMemory`** at low memory settings: root cause was downloading every file into memory regardless of type or size. Fix: add a file-type allowlist and a hard file-size cap *before* download, and give the function generous memory headroom.
- **Sync Lambda timing out** at the default 5-minute Lambda limit: simply raise `timeout` toward Lambda's actual maximum (900s) — listing + downloading across several accounts, one with a large file count, can legitimately take that long.
- **Runaway embedding cost**: root cause was a text-extraction fallback that blindly UTF-8-decoded *any* unrecognized binary content (e.g. photos, video) as "text," which then got chunked and embedded — thousands of garbage embedding calls per binary file. Fix: an explicit content-type allowlist with no decode-and-hope fallback, plus a hard per-file cap on chunks embedded, applied independently at both the download layer and the embedding layer. Verified after the fix: a single large spreadsheet that would have produced ~35,000 chunks was correctly truncated to the configured cap.
- **`s3vectors:QueryVectors` alone isn't sufficient** for the query Lambda — the underlying API call also requires `s3vectors:GetVectors`, or it fails with `AccessDeniedException` even though the policy "looks" complete.
- **Newer Bedrock generation models reject direct on-demand invocation** — `ValidationException: ... isn't supported ... use an inference profile`. Fix: use the model's regional inference profile id (discoverable via `aws bedrock list-inference-profiles`) instead of the bare foundation-model id, and grant IAM permission on both the inference profile ARN and the underlying foundation-model ARN(s).
- **A resource replacement not cascading**: forcing recreation of the vector bucket did not automatically recreate its dependent vector index, since the index's own declared inputs hadn't changed from Terraform's point of view. Fix: explicitly target the dependent resource too (`terraform apply -replace=<vector_bucket>` **and** `terraform apply -replace=<index>`), and verify via a direct list-API call rather than trusting the plan alone.
- **SigV4 signature mismatches when testing the query endpoint**: before assuming a code or credentials bug, rule out the mundane causes first — system clock drift, stray characters accidentally copy-pasted into the URL (terminal prompt artifacts are an easy source of this), and stale credentials shadowed by environment variables.
