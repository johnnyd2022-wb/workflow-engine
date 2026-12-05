# Plan: Xero sync service (wb XERO-BG-SYNC)

Status: founder-approved direction, 2026-12-01. Built in the XERO-BG-SYNC MR (spec `.agents/specs/xero_sync.md`,
operations `docs/xero-sync-worker.md`); shipped switched off in prod.

## Why

Every Xero sync currently runs **inside a web request**:
- `POST /api/crm/xero/sync` and the OAuth callback (`oauth_routes.py:256,294-296`);
- invoice create and authorise (`crm_service.py:533,592`).

A sync makes many Xero API calls and holds one DB transaction to the end (`xero_sync_service.py:729,813`). It
occupies one of the 8 gunicorn request threads for its whole duration, and the user waits on it. See backlog item 4
in `.agents/reports/perf/2026-11-backlog.md`.

## Decision: a standalone Xero sync service

The founder asked for a standalone service so that no Xero work ever uses app threads.

- **It's the same Python codebase and image, with its own process and container.** Use the entrypoint
  `uv run workflow xero worker` and the container `xero-sync-<env>` (local, test, prod). Reuse `XeroSyncService`,
  the repositories, tenant scoping, be-cache triggers and FIFO allocation unchanged. Don't fork the logic into
  another language: Xero sync is a few slow API calls plus DB writes, not connection fan-out, which is why Pulse is
  Go and this isn't.
- **It's the only thing that talks to Xero for sync.** It owns:
  - Xero's rate limits: 60 calls/min and 5,000/day per tenant, with backoff on 429 and `Retry-After`;
  - token refresh;
  - retries;
  - a per-org advisory lock, so two syncs for one org never overlap.

  The web app never calls Xero sync directly again.
- **Triggers** (all asynchronous, so the app only enqueues):
  1. **Hourly** incremental sync for every org with a live Xero connection. Stagger orgs with jitter. This
     replaces any need for a 2am job, and it keeps refresh tokens alive (they expire after 60 days unused).
  2. A **`xero_sync_requests`** table (org, kind, requested_by, requested_at, status, started_at, finished_at,
     error). The "Sync now" button and the invoice create/authorise paths insert a row and return immediately. The
     worker claims rows with `FOR UPDATE SKIP LOCKED`, and coalesces duplicates per org.
  3. Later, Xero **webhooks** (Invoices, Contacts, Credit Notes) can enqueue the same rows. That's a separate task
     (`XERO-WEBHOOKS`): it needs a public endpoint, HMAC signature checks and a Cloudflare route.
- **UI:** keep "Sync now", but make it non-blocking: it enqueues, then shows "Syncing…". Show **"Last synced from
  Xero: N min ago"** on the Xero/CRM pages, with a clear error state if the last run failed. The founder may later
  choose to remove the button, so build it so that's a template-only change. When a sync finishes, publish a Pulse
  hint (`org:<id>:xero`, kind `xero.synced`), falling back to the existing poll, so open pages refresh by
  themselves.
- **Transactions:** at least one transaction per org per run. Prefer committing per page or batch, so a long sync
  doesn't hold one transaction for minutes. A failure in one org never affects the others.
- **Write only what changed:** today every upsert rewrites `updated_at` (`xero_invoice_repo.py:43`), which would
  bump be-cache generations every hour for nothing. Compare and skip unchanged rows. Add a test proving an
  unchanged sync bumps no generation.
- **Operations:**
  - a kill switch (`[xero_sync] enabled`, off by default in prod until the founder enables it);
  - a health and readiness endpoint, or heartbeat row;
  - structured logs and OTel spans per org run;
  - metrics: last success per org, run duration, API calls, and 429s;
  - an alert when an org hasn't synced successfully in 3 h.

  Add it to `docker-compose` for local, and to `run_test.sh` and `run_prod.sh` with the same optional-start
  pattern as be-cache. A failed start never fails a deploy.
- **Rules that apply:**
  - IDs, not names ([[feedback-ids-not-names]]): match Xero entities to Biz-e by stored Xero ids and FKs, never by
    names.
  - Private test DBs only.
  - No production data touched by tests.
  - The service never runs migrations.

## Acceptance

- No request handler calls Xero sync code. Add a test or a Semgrep rule asserting that `XeroSyncService` is only
  imported by the worker and CLI.
- Pressing "Sync now" returns in under 100 ms and enqueues one row. Repeated presses coalesce.
- The hourly run syncs every connected org, skips disconnected ones, and isolates a failing org.
- No two syncs for one org ever run at once. Prove it with a concurrency test.
- An unchanged sync writes nothing and bumps no be-cache generation.
- 429 handling: backoff respects `Retry-After`, and no org exceeds the per-tenant limits in a simulated burst.
- "Last synced" and the error state render correctly, and Pulse refreshes an open page. With Pulse off, the poll
  fallback works.
- Kill switch: when it's off, nothing runs and the button explains why.
