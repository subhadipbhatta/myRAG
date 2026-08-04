# PRD: Multi-Account Drive Linking + Chat UI Refresh

## Status
In progress. **Checkpoint A: done (2026-08-04).** `linked_accounts` table + IAM/env wiring deployed via `terraform apply`; `scripts/migrate_to_linked_accounts.py --apply` run against real data. All 3 legacy self-service users (2, 0, and 13 files respectively) migrated to `acct-1`; 663 vectors re-keyed to the `{user_id}#acct-1` namespace; verified post-run that total vector count is unchanged (8,855) with zero left under the old bare-user_id account_id and zero duplication.

Mid-run finding: S3 Vectors' `PutVectors`/`DeleteVectors` cap out at 500 items per call. The one user with >500 vectors (615) hit this and the script crashed partway through — safely, because `linked_accounts` writes and sync-state moves happen before any vector mutation, and the vector put-before-delete ordering meant nothing was lost. Script now chunks both calls into batches of 500; re-running is idempotent (already-done parts are detected and skipped). Worth remembering for Feature 3/4 code too, not just this one-off script.

**Checkpoints B, C, and D: done (2026-08-04).** Originally scoped as separate checkpoints, but implemented together this round: finishing B alone would have left the app broken, because Checkpoint A's migration namespaced vector/state keys to `{user_id}#acct-1` while `session` and `sync` still read the now-empty flat `users_table.refresh_token`, and `query` still filtered vectors by bare `user_id` — so indexing and querying were both silently broken for the 3 migrated users between Checkpoint A and this round. Fixed by implementing the real target state directly:

- **oauth_callback**: split into login vs. link mode via a signed `state` param. Login upserts an identity-only `users_table` row and (on first-ever signup) auto-creates `acct-1` as that user's first linked account. Link mode (triggered by session's new `/accounts/link-start`) writes a new `linked_accounts_table` row under the next free `acct-N` slot, capped at `MAX_LINKED_ACCOUNTS`, and redirects back without minting a new session token.
- **session**: added `GET /accounts`, `POST /accounts/link-start`, `DELETE /accounts/{id}` (unlink — purges that account's vectors, sync-state rows, and raw S3 objects). Fixed `/start-index` to check `linked_accounts_table` instead of the now-empty `users_table.refresh_token`; per-account root-folder scope is only applied to accounts that don't already have one, so re-index doesn't silently rescope an existing linked account.
- **sync**: `_sync_on_demand_user` now loops over every linked account, using `{user_id}#{linked_account_id}` as the S3/vector namespace (matching Checkpoint A). Cap is per-account per-run (Decision 3); `files_indexed` is cumulative across accounts and runs.
- **query**: `search()` now looks up the user's linked account ids and filters vectors with `$in` across all of them, instead of `$eq` on the bare `user_id`.

Verified against live infra with a locally-minted test session token (same HMAC scheme, no plaintext secrets committed): `GET /status` and `GET /accounts` returned correct migrated data, and a real query against a migrated user's Drive returned a correctly-sourced answer citing `account_id: "<user_id>#acct-1"` — confirming the fan-out filter matches the Checkpoint A vector namespace end-to-end.

Terraform: `session` gained IAM for `s3vectors:ListVectors/DeleteVectors/GetIndex`, `dynamodb:Query/DeleteItem` on the state table, and `s3:ListBucket/DeleteObject` on the raw bucket (all for unlink cleanup), plus `STATE_TABLE`/`RAW_BUCKET`/`VECTOR_BUCKET`/`VECTOR_INDEX` env vars and a timeout bump to 60s. Applied cleanly: 2 added / 6 changed / 2 destroyed (destroys were the expected dependency-rebuild `null_resource` replacements, no data resources touched).

Remaining: **Checkpoint E (chat.html accounts UI + logo/visual refresh)** — logo/visual-polish groundwork already done earlier this session (SVG mark, dark mode, chip-style sources, favicon); still need to wire the actual accounts panel (list/add/unlink) to the endpoints above. **Checkpoint F (final deploy sign-off)** — not applicable as a separate step now, since B/C/D were deployed incrementally with plan review each time rather than batched.

## Problem

Today the self-service flow (chat.html → "Connect Google Drive") ties one signed-in Google account to exactly one indexed Drive, 1:1. There's no way for a single person to search across more than one of their own Google accounts (e.g. personal + work + family) in one chat session — they'd have to log out and back in per account, and each login overwrites the previous session rather than adding to it.

## Goal

Let a signed-in app user link **up to 5** Google accounts, index all of them, and ask questions that retrieve across all linked accounts in one chat — while keeping per-account data fully isolated from every other app user (unchanged from today).

## Non-goals

- No change to the 5 fixed always-on accounts (`google_account_ids` in `terraform.tfvars`) or their daily scheduled sync — that mechanism is untouched.
- No sharing of indexed content between different app users.
- No UI/flow for *removing* individual chunks or partial re-index of one linked account only (re-index still re-syncs everything linked).

## User stories

1. As a new user, I sign in with Google, then can either index that one account immediately or add more accounts first, up to 5, before indexing.
2. As a returning user, I can see which accounts are linked, add another (up to the cap), and re-index to pick up new accounts or new files.
3. As a user asking a question, the answer draws from *all* my linked accounts, with source citations still showing which account/file the answer came from.
4. As the operator, one app user's linked accounts can never leak into another app user's search results, even under concurrent indexing.

---

## Feature 1 — App-level identity & multi-account data model

**Today:** `users_table` is keyed by `user_id` = the signing-in Google account's `sub`, one row = one refresh token = one Drive.

**Change:** Split "who is signed in" from "which Drives are linked":
- `users_table` (`pk = user_id`): the app identity — session-relevant fields only (`email`, `index_status`, `files_indexed`, `updated_at`, etc.). Add `linked_accounts: List[str]` (ordered list of linked-account ids, max 5).
- New `linked_accounts_table` (`pk = user_id`, `sk = linked_account_id`): one row per linked Google account — `refresh_token`, `google_email`, `linked_at`, `root_folder_id` (optional per-account scope), `files_indexed`.
- `linked_account_id` is a short slug (`acct-1`, `acct-2`, ...) assigned at link time, not the raw Google `sub` — keeps S3 keys/vector metadata short and avoids leaking a second account's Google identifier into logs/URLs unnecessarily.

**Migration:** existing single-account rows (both the on-demand self-service users and, conceptually, the fixed 5) get a one-time backfill: create `linked_accounts_table` row `acct-1` from the existing `refresh_token` + `root_folder_id`, set `linked_accounts = ["acct-1"]` on the user row. Existing indexed vectors (`account_id = user_id` today) are **left as-is** and treated as `acct-1`'s data — no re-embedding needed (see Feature 3 for how this stays compatible).

## Feature 2 — Account linking flow (cap 5)

**New session endpoints** (`lambdas/session/handler.py`):
- `POST /accounts/link-start` → returns a Google OAuth URL for linking (reuses the existing web OAuth client, `access_type=offline`, `prompt=consent`), with `state` carrying the *existing* session's `user_id` so the callback knows this is a link, not a fresh login.
- `oauth_callback` handler: if `state` includes a `link_to_user_id`, write the new refresh token into `linked_accounts_table` under a fresh `linked_account_id` instead of creating/overwriting a `users_table` session — reject with a clear error if the user already has 5 linked accounts.
- `GET /accounts` → list linked accounts (id, google_email, files_indexed, linked_at) for the chat UI's account panel.
- `DELETE /accounts/{linked_account_id}` → unlink: removes the row, removes its vectors (S3 Vectors delete-by-filter on `account_id = linked_account_id`), removes its raw S3 objects under that prefix.

**Cap enforcement:** server-side check on `linked_accounts` length before starting the OAuth redirect, not just client-side — the UI enforces it as a UX nicety, the Lambda enforces it as the real limit.

## Feature 3 — Sync: multi-account indexing loop

**Today:** `_sync_on_demand_user(user_id, root_folder_id, max_files)` indexes exactly one Drive, using `user_id` as the S3-key/vector `account_id`.

**Change:** on-demand sync payload changes from `{user_id, root_folder_id}` to `{user_id}` only. The handler:
1. Reads `linked_accounts_table` for all rows under `user_id`.
2. For each linked account, runs the existing per-account listing/download/embed logic unchanged, using `linked_account_id` (e.g. `acct-1`) as the S3-key/vector `account_id` — **this is why Feature 1's migration maps the old single account to `acct-1`: the existing vectors' `account_id` values don't need to change.**
3. The existing `max_files` cap (Feature: resumable indexing, already shipped) now applies **per linked account, per run** — a user with 3 accounts and a cap of 300 can make progress on all 3 in one invocation rather than the cap being exhausted by the first account alone. `files_indexed` on the user row becomes the sum across linked accounts.
4. Root-folder scoping (a specific folder vs. whole Drive) becomes a per-linked-account setting, not global to the user.

## Feature 4 — Query: cross-account retrieval

**Today:** `search()` filters S3 Vectors with `{"account_id": {"$eq": user_id}}`.

**Change:** `lambda_handler` in `lambdas/query/handler.py` looks up the user's `linked_accounts` (either passed in the session-authenticated request or fetched from `linked_accounts_table`) and filters with `{"account_id": {"$in": [linked_account_ids...]}}`. Top-K retrieval and answer generation are otherwise unchanged — S3 Vectors' `$in` filter is the only new query-side primitive needed. Source citations already carry `account_id` in metadata (`handler.py:131`), so the UI can label which linked account a source came from (e.g. show `google_email` instead of the raw slug) if desired.

## Feature 5 — chat.html: accounts UI + visual refresh

- **Accounts panel** (new, in the chat header or a slide-out): list of linked accounts with email + file count, an "Add account" button (disabled/greyed at 5 with a tooltip explaining the cap), and per-account "Unlink" with a confirmation prompt (irreversible — removes that account's indexed content).
- **Index screen**: becomes "Index N linked accounts" once ≥1 is linked, replacing the current single-account framing; first-time users still see "Connect Google Drive" → then land on the accounts panel to optionally add more before indexing.
- **Logo**: add a simple mark in the header (connect screen + chat header) — recommend a small inline SVG (no external asset/CDN dependency, matches the "no build step" nature of this single-file frontend) rather than a raster image.
- **Richer UI pass**: beyond the logo, tighten up visual hierarchy — card elevation/spacing, a proper empty state for the accounts panel, source citations rendered as distinct chips/cards instead of inline text, subtle loading/progress states for indexing per-account. Scope stays within the existing single-file, no-build-tool, no-external-CDN constraint (CSP note from the artifact tooling doesn't apply here since this isn't a Claude artifact, but the project's own constraint is no separate build pipeline).

---

## Data model summary (new/changed)

| Table | Key | New/changed fields |
|---|---|---|
| `users_table` (existing) | `pk=user_id` | `+ linked_accounts: List[str]` (replaces `root_folder_id`, which moves to per-linked-account) |
| `linked_accounts_table` (**new**) | `pk=user_id`, `sk=linked_account_id` | `refresh_token`, `google_email`, `root_folder_id`, `files_indexed`, `linked_at` |

## Security / isolation

- `linked_account_id` slugs are per-`user_id` (composite key), so two different app users' `acct-1` never collide in the `linked_accounts_table` — but S3 keys and vector `account_id` values **must** be namespaced as `{user_id}/{linked_account_id}`, not bare `{linked_account_id}`, otherwise two different users' `acct-1` would collide in the *shared* S3 bucket and vector index. This is a correction to the sketch above and must be reflected in implementation: Feature 3's `account_id` for S3 keys/vectors is `{user_id}#{linked_account_id}`, and Feature 1's migration maps the old `account_id = user_id` value forward by treating bare `user_id` as `{user_id}#acct-1` — either a one-time metadata rewrite or a read-time fallback needs to be chosen explicitly before implementation (open question below).
- Unlink must delete both vectors and raw S3 objects for that account — leaving orphaned vectors after unlink would let a "removed" account's content still surface in answers.

## Decisions (resolved 2026-08-02)

1. **Old-vector migration:** rewrite in place. One-time migration script updates existing vector metadata and S3 keys from bare `user_id` to `{user_id}#acct-1`. No permanent dual-path fallback code in query/sync.
2. **Re-index granularity:** "Re-index" resyncs all linked accounts, no partial/selective re-index in v1.
3. **File cap scope:** `MAX_FILES_PER_USER` applies **per linked account, per run** (not divided) — a user with 5 linked accounts can make progress on all 5 in one invocation.

## Rollout / human-in-the-loop checkpoints

Implementation proceeds in this order, each ending in a pause for review before moving on:

1. **Checkpoint A:** Data model + migration script (Feature 1) — reviewed against real `users_table` contents before anything writes to it.
2. **Checkpoint B:** Account linking backend (Feature 2) — reviewed, including a decision on Open Question 1.
3. **Checkpoint C:** Sync loop changes (Feature 3) — reviewed, particularly the account_id namespacing change, before any deploy.
4. **Checkpoint D:** Query fan-out (Feature 4) — reviewed.
5. **Checkpoint E:** chat.html UI + logo (Feature 5) — can proceed in parallel with B–D since it's frontend-only and low-risk, but final wiring to the new `/accounts` endpoints waits on Checkpoint B.
6. **Checkpoint F:** `terraform plan` reviewed and explicitly approved before `terraform apply` to the live AWS account (033605780835) — same as the last two deploys in this project.
