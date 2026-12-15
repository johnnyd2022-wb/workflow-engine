# SPEC: xero_sync
status: approved-unattended
name: Standalone Xero sync service (wb XERO-BG-SYNC)
slug: xero_sync
blueprint: app/features/xero_sync/ (worker, queue, scheduler; no new blueprint, the existing Xero routes enqueue)
url_prefix: none (existing /api/crm/xero/* and /api/costing/purchases/* routes)

Source: founder-approved plan `.agents/plans/xero-sync-service.md` (merged in !791), brief
`.agents/tmp/briefs/xero-bg-sync-20261201.md`, perf backlog item 4.

## Description
Every Xero sync today runs inside a web request: `POST /api/crm/xero/sync`, the OAuth callback's first
sync, the incremental sync after invoice create and authorise (`crm_service.py:533,592`), and the costing
historical purchases run (`costing/routes.py:590`). Each holds one of 8 gunicorn threads, and one DB
transaction, for the whole sync. This feature moves all of it to a standalone worker process:
`uv run workflow xero worker`, running from the same image in its own container `xero-sync-<env>`.
Web requests only insert a row into a new `xero_sync_requests` queue and return. The worker claims rows
with `FOR UPDATE SKIP LOCKED`, runs at most one sync per org at a time (Postgres advisory lock), runs
an hourly staggered incremental sync for every connected org, respects Xero's per-tenant rate limits
(60/min, 5,000/day) and `Retry-After`, isolates a failing org from the rest, and publishes a Pulse hint
when a sync finishes. Upserts write only rows that changed, so an unchanged sync bumps no be-cache
generation. The UI's "Sync now" enqueues and shows "Syncing…", and every Xero page shows
"Last synced from Xero: N min ago" plus a clear error state.

## Users & permissions
- roles: unchanged. Enqueue a sync = `sales.manage` (`crm.crm_oauth.*`); see sync state = `sales.view`
  (`crm.crm_oauth.xero_status`); historical purchases = `costs.manage` to start, `costs.view` to read.
- tenant_scoped: yes. Every `xero_sync_requests` row carries `org_id`; every repository method takes
  `org_id`; the worker runs each org inside `tenant_scope(org_id)` and uses `unscoped()` only for the
  cross-org claim and scheduler queries, with a comment saying why. The Pulse topic `org:<org_id>:xero`
  is granted only to users of that org with `sales.view`.
- The heartbeat table is not tenant data (one row per worker process: host, pid, beat time).

## Acceptance criteria
- AC1 (import guard): no module reachable from a Flask route imports `xero_sync_service` (the sync
  code). A test walks the static import graph (including function-local imports) from every module
  that defines a route and fails if `app.features.crm.services.xero_sync_service` is reachable; the
  only importers are the worker (`app/features/xero_sync/services/runner.py`), `app/cli/*`, and
  `app/features/costing/enable.py` (CLI only, and itself asserted unreachable from routes).
- AC2 (non-blocking enqueue): `POST /api/crm/xero/sync` makes no Xero call, inserts exactly one
  `queued` row and answers `202 {"queued": true, "request_id": ...}`; a second press while that row is
  still queued answers 202 with the same `request_id` and no new row (coalesced, race-safe via a
  partial unique index). Measured in the test: the handler returns in < 100 ms with Xero stubbed to
  sleep 2 s (proving Xero isn't called). Invoice create/authorise and the OAuth callback enqueue an
  incremental/full row instead of syncing; `POST /api/costing/purchases/historical-run` enqueues a
  `historical_purchases` row and returns 202, and `GET /api/costing/purchases/historical-run/<id>`
  reports its state and counts; another org's (or an unknown) `request_id` answers 404.
- AC3 (hourly scheduler): one scheduler pass enqueues an incremental sync for every org with a
  connected Xero tenant whose last scheduled/finished sync is older than 60 min plus that org's
  jitter (0-10 min, stable per org), skips disconnected orgs and orgs with a sync queued or running,
  and a run where one org's sync raises still completes the other orgs (the failing org's row ends
  `failed`, the others `done`).
- AC4 (no overlap): two workers draining the same queue concurrently never run two syncs for one org
  at once (proved with two threads and a sync stub that records overlap); the second worker defers
  that org's row (`queued`, `not_before` in the future) instead of running it.
- AC5 (write only changes): an incremental sync whose Xero responses are identical to what is already
  stored (contacts, invoices with line items, credit notes with lines) issues no INSERT/UPDATE/DELETE on
  any be-cache generation table, so `cache_generations` for the org is unchanged, and adds no
  `entity_events` row; the same sync with one invoice changed bumps the generation once and updates
  only that invoice. `updated_at`/`last_synced_at` move only on rows whose content changed. Covers a
  costing org too: no `costing_settings` write when the purchases window returned no documents.
- AC6 (rate limits): a 429 with `Retry-After: N` (N <= 60) waits N s (never less) before the retry; a
  429 with N > 60 (the daily limit) stops the org's sync and requeues its row with
  `not_before = now + N`; in a simulated burst of 200 calls against one tenant the limiter never lets
  more than 60 calls into any 60 s window, and stops the tenant at its daily budget while a second
  tenant still proceeds.
- AC7 (UI): Customers, Sales configuration and Settings › Integrations show "Last synced from Xero:
  N min ago" (from the last completed sync), "Syncing…" while a request is queued or running, and an
  error state with a plain-words message (reconnect needed / rate limited / failed, retrying) when the
  latest run failed, never raw exception text. When a sync finishes, an open page refreshes on the
  `xero.synced` Pulse hint on `org:<org_id>:xero`; with Pulse off its poll does the same. The "Sync now"
  button lives in one include and the component works with it removed.
- AC8 (kill switch): with `[xero_sync] enabled = false` (prod.ini and prod.ini.template) the worker
  claims nothing and schedules nothing (it keeps its heartbeat), `POST /api/crm/xero/sync` answers
  `409 {"error": "xero_sync_disabled"}` without inserting a row, and the button area says Xero sync is
  switched off on this server. `BIZE_XERO_SYNC_ENABLED=0` can force it off; nothing can force it on.
  Also while off: `POST …/historical-run` answers 409 without a row, and the OAuth callback, invoice
  create and authorise insert no row (their own Xero action still happens).
- AC9 (operations): a heartbeat thread (own connection) beats every 30 s, also during a long sync; `workflow xero health` exits 0 when
  the heartbeat is < 2 min old and non-zero otherwise (the container's health check). Each org run
  has an OTel span `xero_sync.run` and structured logs `xero_sync.run_started|run_finished|run_failed`;
  metrics: `xero_sync.runs` (by outcome), `xero_sync.run_duration_ms`, `xero_sync.api_calls`,
  `xero_sync.rate_limited`, and an observable `xero_sync.last_success_age_s` per org. An org with a
  connected tenant and no successful sync for > 3 h is logged `xero_sync.stale` once per hour and shown
  as stale in the status API.
- AC10 (recovery): a request left `running` by a worker whose heartbeat is older than 5 min (it died, or
  a deploy replaced it) is requeued by the next worker (attempts < 3) or marked `failed`; the page then
  stops saying "Syncing…". Proved by a test that kills nothing but backdates the heartbeat.
- AC11 (Pulse grant): the topic provider grants `org:<org_id>:xero` to a user of that org with
  `sales.view`, and not to a same-org user without it; it never returns another org's topic.

## Round 1 resolutions (spec-critic gaps, unattended: each is a reviewable decision)
- ASSUMPTION (G1, AC5): `crm_xero.sync_completed` is emitted only when the sync changed at least one
  record (the Home feed already hides completed syncs without sales); failed/partial runs still emit
  `crm_xero.sync_failed`. The purchases cursor advances only when the window returned documents (an
  empty window means nothing to skip past); `base_currency`/`purchases_tenant_id` are written only when
  they differ. `reconcile_org`, month-end snapshots and the purchase/account upserts must be write-free
  on an unchanged sync where they touch a generation table; the AC5 test is the proof. Rejected:
  excluding costing orgs from AC5.
- ASSUMPTION (G2, AC10): each worker process has a random `worker_id`; a claimed row records it
  (new column `worker_id`). A row is reclaimed when its worker's heartbeat row is older than 5 min or
  missing. Rejected: a fixed 30-min timeout (shows "Syncing…" for 30 min after every deploy).
- ASSUMPTION (G3): the per-org lock is a session-level `pg_try_advisory_lock` on a dedicated connection,
  held across the run's commits and released in `finally` (and by Postgres if the process dies). The
  sync commits per phase (contacts, credit notes, invoices, purchases) and every 200 records inside a
  phase; the AC4 test's stub commits mid-run. The CLI `enable_costing` historical run takes the same lock.
- ASSUMPTION (G4): one worker process runs one org at a time (serial); the heartbeat is a separate
  thread so health stays green through a long sync.
- ASSUMPTION (G5): kill switch off means: Sync now → 409; the OAuth callback, invoice create and
  authorise queue nothing (their own Xero action still happens); historical run → 409 with the
  disabled message; the CLI `workflow costing enable --history-from` still runs (an operator command,
  not a request handler). Turning it on later, the hourly scheduler picks every connected org up.
- ASSUMPTION (G6): `POST …/historical-run` → `202 {queued, request_id, status}`; `GET
  …/historical-run/<request_id>` → `200 {request_id, status, result: {documents, lines, auto_recorded,
  from, to} | null, error_code, error}`, 404 for another org's id or an unknown id. The dialog polls
  it every 2 s (stops after 10 min) and keeps "Loading from Xero…" until done. Policy: `costing.*` read
  rule (`costs.view`), staff-site registry `blocked`, OpenAPI regenerated.
- ASSUMPTION (G7): `/api/crm/xero/status` keeps its fields and adds `sync`: `{enabled, disabled_message,
  state: idle|queued|running, request_id, last_success_at, last_finished_at, error_code, error, stale,
  worker_alive}`. It stops refreshing the token in the request (no Xero HTTP call); `reconnect_required`
  comes from the stored token being invalidated or the last run's `error_code=reconnect_required`.
  User-action calls (invoice create/authorise/PDF, contact push) still refresh when they need to.
- ASSUMPTION (G8): the web and worker processes each keep their own per-tenant limiter, so a user action
  during a sync can push one tenant over 60/min; Xero's 429 then backs off. In a web request a 429 with
  `Retry-After` > 10 s raises at once (no request sleeps longer than 10 s); in the worker the cap is 60 s.
  The daily budget is 4,900 calls per rolling 24 h per tenant (AC6's "daily budget").
- ASSUMPTION (G10): tests that asserted a synchronous sync result move to "POST, then drain the queue
  in-process with the worker's `run_pending()`, then assert the same outcome": test_crm.py
  `TestManualSyncFailures`, test_sales_matching.py:516, test_costing_rules.py ac18/ac20/ac85,
  test_costing_bills.py ac100, test_costing_auto_record.py:291, test_xero_oauth_routes.py. Each keeps
  its assertion; only the trigger changes.
- ASSUMPTION (G11): a newly created invoice appears in Biz-E lists after the queued sync (seconds with
  the worker on; after enabling while prod's switch is off). The create response already carries the
  number, status, total and dates, which the dialog shows. Rejected: writing the invoice locally from
  the create response (a second sync path that skips FIFO allocation).
- ASSUMPTION (G12): `coalesce_key` = "" for incremental/full, "<from>:<to>" for historical runs.
  `coalesced_into` = the id of the run that answered a request it never ran itself. A queued full
  answers a later incremental request (no new row); a finished sync marks queued incrementals
  requested before it started as done, `coalesced_into` = its id.
- ASSUMPTION (G13): the scheduler reads the newest incremental/full request's `requested_at` for the
  org (any status); jitter = `int(sha256(org_id)) % (jitter_minutes*60)` seconds. Config keys
  `[xero_sync] enabled, interval_minutes=60, jitter_minutes=10, stale_after_minutes=180` in all six ini
  files; `enabled=false` in prod.ini and prod.ini.template only.
- ASSUMPTION (G14): no new route besides `GET /api/costing/purchases/historical-run/<id>`; changed
  codes: `POST /api/crm/xero/sync` 202/409 (was 200/401/502), historical-run 202/409. Xero's token
  endpoint is called by the worker's refresh (existing code).
- ASSUMPTION (G15): the 3 h alert is the `xero_sync.stale` structured log (once per org per hour) plus
  the `xero_sync.last_success_age_s` gauge a Grafana alert can use, and `stale: true` in the status
  API; no alert rule is provisioned here. No new dialogs are added (the historical run keeps its
  existing dialog); existing dialogs are unchanged.
- ASSUMPTION (G17): AC2 proves "doesn't wait on Xero" by the Xero stub recording zero calls; the
  < 100 ms figure is asserted against a 500 ms ceiling to stay stable on shared CI runners.

## Round 2 resolutions
- ASSUMPTION (R2-G7): while the kill switch is off, `get_xero_status` keeps refreshing a near-expiry
  token in the request exactly as today (so an idle prod org's refresh token stays alive); once it is
  on, the status read never calls Xero and the worker's hourly sync keeps tokens alive. Rejected: a
  worker token-refresh loop while the switch is off ("off" must mean the worker calls nothing).
- ASSUMPTION (R2-L1): `workflow xero health` passes when a heartbeat row for this host (container
  hostname) is < 2 min old; a worker deletes heartbeat rows older than 1 day when it starts.
- ASSUMPTION (R2-L3): the historical-run dialog polls for up to 10 min; then it closes with a notice
  "Still loading from Xero. The purchases appear here when it finishes." and the list reloads on the
  next visit. The run itself is unaffected.

## Data model
- changes: new table `xero_sync_requests` (id, org_id FK organisations CASCADE, kind
  `incremental|full|historical_purchases`, coalesce_key, triggered_by, requested_by FK users SET NULL,
  requested_at, status `queued|running|done|failed`, not_before, attempts, started_at, finished_at,
  sync_job_id FK xero_sync_jobs SET NULL, worker_id, params JSONB, result JSONB, error_code, error_message,
  coalesced_into, created_at, updated_at; partial unique index (org_id, kind, coalesce_key) WHERE
  status='queued'; index (status, not_before); index (org_id, requested_at DESC)). New table
  `xero_sync_heartbeats` (worker_id PK, hostname, pid, started_at, beat_at, enabled).
- destructive: no. Additive migration, downgrade drops only the two new tables.

## External surfaces
- Xero Accounting API (existing calls, now only from the worker for sync). Tests never call the real
  Xero API and never use real tokens: Xero is stubbed at `XeroAPIClient`'s methods or the SDK call.
- Postgres NOTIFY to Pulse (`pg_notify`, existing `app.core.realtime.publish`).
- A new long-running process/container `xero-sync-<env>` started by `scripts/run_test.sh`, `scripts/deploy_test_simple.sh` (the CD test deploy) and
  `scripts/run_prod.sh` (optional start, never fails a deploy) and `docker-compose.xero-sync.yml` locally.

## Assumptions
- ASSUMPTION: costing's historical purchases run is "Xero sync code" and moves to the queue too
  (otherwise AC1 can't hold). Rejected: leaving it inline as a one-off; it is the longest Xero call set.
- ASSUMPTION: Xero calls that are user actions with an immediate answer (create/authorise an invoice,
  push a contact, fetch an invoice PDF/online URL) stay in the request; only the *sync* that followed
  them is enqueued. Rejected: queueing user actions, which would need a result channel for each.
- ASSUMPTION: with the kill switch off in prod, prod stops syncing Xero when this merges until the
  founder flips `[xero_sync] enabled` and redeploys (the brief: "nothing auto-enables it in prod").
  The MR says so at the top. Rejected: keeping an inline fallback when disabled (it would keep request
  handlers calling sync code).
- ASSUMPTION: after authorise, the response returns the locally updated invoice (status already set from
  Xero's reply) and the full refresh arrives with the queued sync. Rejected: polling in the request.
- ASSUMPTION: "Sync now" enqueues a full sync (today's default, so deleted-invoice reconciliation still
  runs on demand); scheduled and post-invoice syncs are incremental. A queued full also satisfies a
  later incremental request for the same org (the incremental coalesces into it).
- ASSUMPTION: a request row is retried up to 3 attempts (1 min, then 5 min backoff) for transient
  errors; token-expired and insufficient-scope fail at once with `error_code=reconnect_required`;
  rate-limited requeues at `Retry-After` without spending an attempt.
- ASSUMPTION: the per-record `last_synced_at` now means "last changed by a sync"; the customer drawer's
  label becomes "Updated from Xero". The org-level "Last synced from Xero" is the freshness signal.
- ASSUMPTION: `_link_contact_made_in_bize` (links a Biz-E contact to a Xero contact by exact unique
  name, pre-existing) is unchanged here; wb AUDIT-NAME-AS-ID owns it. Flagged in the MR.
- ASSUMPTION: the rate limiter is in-process per Xero tenant (one worker process per environment);
  the daily budget resets on restart, which is conservative enough with 4,900 used as the cap.

## Webhook trigger (XERO-WEBHOOKS)

`POST /webhooks/xero` authenticates the exact request bytes with the Xero app's webhook key.
A signed contact, invoice or credit note creation or update queues an incremental sync for
each connected organisation matching the Xero tenant. Session cookies cannot select that
organisation. Empty handshake deliveries, unsupported events and disconnected tenants queue
nothing. The sync kill switch still applies. Delivery receipts and queue rows commit together,
so failed requests can be retried. The worker removes webhook receipts older than 35 days.
An invalid tenant ID does not discard other signed events. The receiver limits each IP to
120 requests per minute before reading the body. See `tests/test_xero_webhook.py` and `docs/xero-sync-worker.md`.

## Out of scope
- Applying Cloudflare Access changes. The founder enables the delivery path per environment.
- Removing the "Sync now" button (the founder may do it later, template-only).
- Changing what a sync pulls or the FIFO allocation logic.
- Migrating `g.org_id` call sites.
