# Performance backlog, 2026-11 (wb PERF-CACHE, part 6; covers PERF-SWEEP)

Author: be-cache worker, 2026-11-30. Nothing here is implemented in the be-cache MR except item 0.

## How to read this

- **Measured** means `scripts/perf_cache_baseline.py` / `scripts/perf_cache_load.py` or an ad-hoc probe on
  **synthetic** tenants in a private test DB, shaped like Whistlebird Ltd's real row counts in the shared test DB
  (2026-11-30: 90 executions, 467 lots, 417 Xero invoices, 3,032 events), at 1x and 10x. In-process (Flask test
  client), one host, no TLS, no gunicorn, a warm Postgres. Use these numbers to compare options, not as production
  latency.
- **Estimate** means reasoned from code, with no measurement. **Unknown** means it needs production telemetry,
  which this work did not and may not read.
- Ranking: expected value ÷ (effort + correctness risk + operational cost). S/M/L effort is roughly one session,
  a few sessions, or a project.
- In these **in-process** runs the largest share of wall time was Python CPU (55-75% on every endpoint
  measured below), and Postgres was never the bottleneck. That points at application CPU in the 2 gunicorn
  workers × 4 threads (`gunicorn.conf.py:45-50`) as the likely constraint, but production's actual
  constraint is **unknown** until it is measured there (CPU per container, pool waits, queueing). More workers are not free: each adds a 15-connection pool.
  Capacity work (less CPU per request, fewer requests) and latency work (one request faster) are marked separately.

## Baseline (measured, synthetic, 10x tenant unless noted)

| Endpoint | p50 | app CPU | statements | bytes | Who calls it, how often |
|---|---|---|---|---|---|
| `GET /api/core/inventory` (full) | **289 ms** | **221 ms** | 25 | **5.0 MB** | Inventory page on load **and on every batch of inventory events LiveSync delivers** (`inventory-view.js:1107,1151`), execution and process modals, `core.js:117` |
| `GET /api/core/inventory?view=compact` | 73 ms | 60 ms | 5 | 1.37 MB | source map on load and after each burst of inventory events, 500 ms debounce (`sourcemap.js:75,105`), process modals |
| `GET /api/core/inventory?limit=50` | 27 ms | 16 ms | 25 | 54 KB | (no SPA caller uses pages today) |
| `GET /api/core/dashboard/summary` | 54 ms (1x: 40) | 30 ms | 44 | 10.5 KB | Home: load, every 60 s per visible tab, and after changes to the five synced entity types, 500 ms debounce per tab (`dashboard.js:600-629`) |
| `GET /api/core/system-findings` | 21 ms | 13 ms | 22 | **45 KB** (1x: 4.2 KB) | sidebar badge on **every boosted navigation** (`base_spa.html:1152`) and on LiveSync events |
| `GET /api/core/getting-started` | 9 ms | 6 ms | 10 | 1.7 KB | every Home load until setup is complete |
| `GET /api/core/changes` (poll) | 4 ms | 3 ms | 4 | 46 B | **every visible tab, every 3-15 s** (`live-sync.js:24-51`) |
| `GET /core` (HTML shell) | 6 ms | 4 ms | 5 | 127 KB, 64 assets | every full load; boosted navigations fetch the page HTML |

Summary sections (10x, mean ms per request): live compliance checks 13.9, audit log ×2 10.2, sales overview 8.8,
sales daily MTD 3.9, event series 3.9, execution series 2.0, operations counts 1.9, planning 1.9, system status 1.7.

## 0. Done in this MR: be-cache for Home's sales figures

Measured (10x, 40 runs, in-process): summary p50 53.8 → 45.2 ms, p95 66.6 → 55.5 ms, app CPU 30.2 → 23.8 ms,
statements 44 → 40 (first build). With the cache off the summary is now 41 statements (was 44): Home's month and
month-to-date views come from one read of invoices and credit notes (`XeroInvoiceRepository.home_revenue`). Under
concurrent load with overlapping writes, see the MR's load table.

## Ranked backlog

### 1. Bound the inventory list (Bounded data loading; capacity and latency). Measured. Effort M. Risk low-medium.

- **Evidence:** the full list is 289 ms / 221 ms CPU / 5.0 MB for a 4,670-lot tenant, and it scales linearly with
  lots. The Inventory page refetches all of it for every batch of `inventory_item` events LiveSync delivers
  (`inventory-view.js:1151-1161`, per the Pulse survey). The source map refetches the 1.37 MB compact view and
  out-of-stock after each burst of inventory events, debounced by 500 ms (`sourcemap.js:55-76`). The endpoint already supports `limit`/`cursor`
  (`inventory_routes.py:153`); no SPA caller uses them. One busy tenant with five Inventory tabs open costs about
  1.1 CPU-seconds per stock movement, roughly a quarter of one worker's four threads for a second.
- **Action:** page the Inventory grid (cursor, 50-100 rows, server-side search and filter), and on a LiveSync event
  refetch only the changed ids (the feed already carries `inventory_item_id`). Make the modals' "pick an item"
  lists search-as-you-type against a paged endpoint. Keep `view=compact` for the source map, but refetch per id.
- **Validation:** add `/api/core/inventory` (with and without `limit`) to `budgets.json` `measure.api` with a large-tenant
  fixture (seed with `perf_cache_baseline.seed(10)`); assert bytes and statements per event-driven refresh in an
  e2e test; RUM page-load for `/core/inventory/view`.
- **Not caching:** inventory is quantity-authoritative and changes constantly. Caching it would add risk and save
  little compared with not sending 5 MB.

### 2. Coalesce live refreshes and move LiveSync to Pulse (Go/SSE workload; capacity). Estimate. Effort S once !778 merges. Risk low.

- **Evidence:** every visible tab polls `/api/core/changes` at 20/min active and 4/min idle (`live-sync.js:24-51`).
  Each poll is 4 statements (session, user, org, head query) even when it returns 304. Per 1,000 visible tabs that is
  67-333 req/s and 270-1,330 statements/s of pure polling (estimate from the cadence × measured cost). Every
  change also makes **every** open Home tab refetch the 44-statement summary (500 ms debounce per tab, not per
  org), and every Inventory tab refetch item 1's 5 MB list.
- **Pulse (!778)** removes the poll: one LISTEN connection per Pulse instance, a hint per event, a 60 s safety net
  (`.agents/reports/pulse/adoption-candidates.md` on `feature/pulse`, ranked item 2). It is shared, not per-client,
  polling. Recommended on top of the survey:
  - **Coalesce per org at publish**, for example at most one `org:<id>:inventory` hint per 1-2 s carrying the set of ids,
    and **jitter the client refetch** by 0-1 s, so a 200-row import is not 200 hints × N tabs.
  - **Invalidate before notifying.** With be-cache's design this holds: the org's generation is bumped by the
    writer's own commit (a deferred trigger, under the counter row's lock), and NOTIFY is delivered only after
    commit, so a refetch prompted by the notification reads the new token. (The first design bumped per
    statement and could miss a commit; the MR !779 review found it, and the fix is covered by
    `tests/test_be_cache_review.py`.)
  - **Reconnect bursts:** after a Pulse restart every client reconnects at once. Use exponential backoff with full
    jitter and a short-lived-ticket refresh (the plan has backoff; add jitter), plus a per-instance accept rate.
  - Keep the 60 s Home timer: it covers time-driven changes no event announces.
- **Validation:** request rate to `/api/core/changes` and `/api/core/dashboard/summary` per active user (OTel
  `http.server.requests` by route) before and after; Pulse connection count and reconnect rate.
- SSE delivery is not cache correctness: be-cache stays exact without Pulse, and Pulse needs no cache.

### 3. Request-local reuse of per-org settings (Request-local reuse; capacity). Measured. Effort S. Risk low.

- **Evidence** (statement trace of one request, 10x): `compliance_profiles` is read **6×** per summary and **6×** per
  system-findings. `entity_events` count subqueries run 5× (the audit-log period helper builds the same base query
  for `count()`, the sale-count and the sync filter, `dashboard_routes.py:199-230`). `core_task_configs` is read 2×,
  `costing_settings` 2× per sales compute (`base_currency` per `_revenue_by` call). That is 10-12 of 44
  statements on Home and 5 of 22 on the badge endpoint, which runs on every navigation.
- **Action:** a `flask.g`-scoped memo for the compliance-profile and costing-settings lookups (per org, per request),
  and fold the audit-log counts into one grouped query. Do not memoise across requests: that is a cache, with an
  invalidation problem.
- **Validation:** tighten the query-count budgets for these two routes in `budgets.json` (they are deterministic),
  and keep equality tests on their payloads.

### 4. Xero sync off interactive workers (Background jobs; capacity, tail latency, robustness). Estimate, duration unknown. Effort M. Risk medium.

- **Evidence:** `full_sync` runs inside `POST /api/crm/xero/sync` and the OAuth callback (`oauth_routes.py:256,294-296`).
  `incremental_sync` runs inline after creating or authorising an invoice (`crm_service.py:533,592`). There is no job
  queue or worker in `app/` (Pulse survey and grep). A sync makes many Xero API calls and holds one DB
  transaction to the end (`xero_sync_service.py:729,813`). One sync occupies one of the eight request threads,
  and a request that runs past `GUNICORN_TIMEOUT` (60 s) can get its worker restarted by the arbiter, which also
  ends that worker's other in-flight requests. How often syncs come near that is unknown.
  Xero's own rate limits can make a sync slow. Real durations are **unknown**: read the OTel spans or
  `xero_sync_jobs` timestamps in production telemetry.
- **Action:** a DB-backed job table (`xero_sync_jobs` already exists) plus a small worker process from the same image
  (`workflow worker`), one job per org at a time (advisory lock), bounded retries with backoff, and status read by
  the existing UI (and pushed by Pulse, adoption item 4). Commit per page of invoices so the generation bumps,
  row locks and the transaction stay short.
- **Validation:** request p99 and thread occupancy during a sync; sync wall time; zero 60 s worker kills.

### 5. Explicit `Cache-Control` on authenticated responses (Delivery; correctness and privacy guard). Measured. Effort S. Risk low.

- **Evidence:** authenticated JSON and HTML carry **no** `Cache-Control`, only `Vary: Cookie` (probed:
  `/api/core/dashboard/summary` before this MR, `/core`, `/core/dashboard`, `/crm/tasks`, `/api/core/inventory`). Cloudflare's
  default does not cache HTML or JSON, and `terraform/` defines no cache rules. But any dashboard-side "Cache
  Everything" rule, or a proxy that ignores `Vary`, could store one person's page. The be-cache endpoint now sends
  `private, no-store`.
- **Action:** an `after_request` default of `Cache-Control: private, no-store` for any response to a request with a
  session or bearer user, unless the view set its own (static, public pages). Then confirm in the Cloudflare
  dashboard that no Cache Rule overrides origin headers for `/core*`, `/api*`, `/crm*`. That is a founder decision with
  Terraform pending, so it is documented here, not changed.
- **Validation:** a test over every registered route asserting the header for an authenticated GET.

### 6. Make versioned static assets immutable (Delivery; perceived latency). Measured. Effort S. Risk low.

- **Evidence:** `/core` references 64 CSS/JS files with a content-digest `?v=` (`static_assets.py:118`), served
  `public, max-age=3600, stale-while-revalidate=60`. After an hour, each full load revalidates up to 64 assets
  through the tunnel.
- **Action:** when `v` equals the file's current digest, send `public, max-age=31536000, immutable`. Otherwise keep
  1 h. Consider bundling the always-loaded shell scripts. Cloudflare's edge cache already holds static extensions.
- **Validation:** RUM web-vitals (LCP, TTFB) and request count per navigation from Faro.

### 7. Slim the badge payload (Bounded data loading; capacity). Measured. Effort S-M. Risk low.

- **Evidence:** `/api/core/system-findings` grows with data (4.2 KB at 1x, 45 KB at 10x) and is fetched on every
  boosted navigation by the sidebar badge, which shows a count (`base_spa.html:1152-1172`). There is a 3 s client cache
  (`core-api.js:310`).
- **Action:** a count-only variant for the badge (`?view=count`) that skips building finding details; the
  Notifications page keeps the full payload.
- **Validation:** bytes per navigation; route CPU in the perf test.

### 8. Size the connection pools to the threads (Connection/concurrency budgets; operational safety). Estimate. Effort S. Risk low.

- **Evidence:** per worker `pool_size=5`, `max_overflow=10` (`app/core/db/__init__.py:49-50`) against 4 threads. Two
  workers can open 30, plus MCP, the admin site, Pulse (1 LISTEN + its queries), migrations and cron `docker exec`
  runs. The test Postgres allows 100. Production's `max_connections` and pool-wait times are **unknown**. The
  extra 10 connections per worker never help a 4-thread worker; they only let a leak or a burst use up the server.
- **Action:** `pool_size = threads`, `max_overflow = 2`, `pool_timeout` 5-10 s (not 30), and export the pool's
  checked-out count and wait time as metrics. **No pooling proxy** (PgBouncer): there is no evidence of connection
  pressure, and transaction pooling would break `pg_advisory_xact_lock` and LISTEN semantics the app and Pulse rely on.
- **Validation:** `pg_stat_activity` by `application_name`; the pool-wait histogram under `perf_cache_load.py`.

### 9. Per-tenant guards on heavy work (Workload isolation; noisy neighbours). Estimate. Effort S. Risk low.

- **Evidence:** rate limits cover only sign-in, the portal, telemetry and MCP (CLAUDE.md, `auth_routes.py` limiter).
  Data export is limited (3/hour). Xero sync, contact import and stocktake commits are not. With 8 threads
  in total, two tenants each running a sync and an import occupy half the capacity for everyone.
- **Action:** one in-flight sync or import per org (advisory lock, 409 "already running"); a per-org concurrency limit on
  the heaviest GETs (item 1 until it is paged); later, item 4's worker gives jobs their own capacity.
- **Validation:** a mixed-load run (`perf_cache_load.py` with a writer per tenant) watching another tenant's p95.

### 10. Large-tenant perf fixtures and p95/p99 in the guardrails (Regression prevention). Measured gap. Effort S-M. Risk none.

- **Evidence:** `budgets.json` was calibrated on an **empty org** (its `_doc`). The last triage run (2026-11-28) shows
  0 ceiling breaches and 1 budget breach (`/crm/tasks`, queries). Item 1's 5 MB response is invisible to a suite that
  measures empty orgs. This covers **PERF-SWEEP**'s intent: a perf-guardrails sweep finds nothing on empty data.
- **Action:** seed one 10x tenant for the perf test (reuse `perf_cache_baseline.seed`), record p95 and p99 as well as
  medians, add bytes as a budgeted metric, and run `scripts/perf_cache_load.py` weekly against main with its mixed
  load (reads, overlapping writes, several tenants), recording to `bize_dev`. Investigate the `/crm/tasks` breach
  in the same sweep.
- **Validation:** the job itself; a deliberate N+1 in a fixture branch must trip it.

### 11. More caching: not justified yet (Valkey expansion). Measured. Effort varies. Risk medium.

Ranked by expected benefit, freshness need, dependency complexity and invalidation fan-out:

| Candidate | Cost now (10x) | Dependencies | Verdict |
|---|---|---|---|
| Summary audit-log + event series | 14 ms | `entity_events` only (append-only, per-org gap-free `seq`: a free token) | **Possible next** after items 2-3. Hit rate is low during activity, because the same events that trigger Home's refetch change it. Measure the hit rate with Pulse first. |
| `getting-started` | 9 ms | ~10 tables across features | No: wide invalidation, and it disappears once setup is done. |
| `system-findings` live checks | 13 ms | compliance, time-sensitive (`hours` units) | No: authoritative compliance and the brief rules it out. The DAG slice is already cached in Postgres. |
| Sales page overview (`CRMService.get_overview`) | not measured | same three tables + line items, mappings, contacts | Plausible second cached read on the same triggers (add `xero_invoice_line_items`, `product_mappings`, `xero_contacts`). Measure the Sales page first. |
| Inventory list | 289 ms | quantity-authoritative, hot writes | No: page it (item 1). |

Do items 1-3 first: they remove work without any staleness risk. On present evidence, be-cache's current value is
less one request's latency than **sharing one computation across all of an org's tabs and users** per
generation. That matters most with many viewers per org, which is unknown for the 500-business target.

### 12. Precomputed summaries / read models. Estimate. Effort M-L. Risk medium-high.

- **Existing:** `entity_event_summaries` (upserted with every event, `event_writer.py`), `system_findings_cache`
  (Postgres, nightly plus invalidation), `stock_value_snapshots` (costing), the Xero local copy itself.
- **Assessment:** no full scan measured here justifies a new incremental aggregate. The sales block scans two months
  of invoices (8.8 ms at 4,170 invoices), and the summary's event counts are indexed range counts. Incremental
  revenue or stock aggregates would need reconciliation jobs and drift alarms, a large correctness cost for a few
  milliseconds. Revisit only if a tenant's per-month invoice volume reaches tens of thousands.

### 13. Delivery and deployment (Delivery). Partly unknown. Effort S. Risk low.

- App and DB share one host and Docker network (`run_prod.sh`, `prod_db.sh`), so DB round trips are sub-millisecond:
  good for the many-small-queries style. Containers run with **no CPU or memory limits** (`deploy_common.sh`
  `docker run` has no `--cpus`/`--memory`), so a runaway export or sync competes with Postgres for the same cores.
  Consider `--cpus` on the app and the future job worker, and leave Postgres unconstrained.
- Compression: the origin sends uncompressed HTML and JSON (127 KB shell, 5 MB inventory). Cloudflare compresses to
  browsers, but the tunnel leg and CPU for large JSON stay. Item 1 matters more than origin gzip.
- gthread 2×4 is right for an I/O-light, CPU-bound Python app on a small host. Raise workers only with measured idle CPU,
  and re-size pools (item 8) when you do. Pulse keeps long-lived connections off gunicorn.
- The edge RTT through the tunnel from NZ users is **unknown**: read Faro TTFB.

### 14. HTMX request volume (HTMX). Measured shape. Effort S. Risk low.

- **Reality check:** HTMX here is navigation only: 128 `hx-boost` links, 8 `hx-trigger`, no `hx-get`/`hx-post`
  fragments and no `every` polling. Request volume comes from **page scripts that run after each boosted swap**
  (Home: summary + getting-started + the badge's system-findings; LiveSync bootstrap), not from HTMX fragments.
- **Observed safeguards:** Home aborts its in-flight summary on `htmx:beforeSwap` (`dashboard.js:581`). That
  cancels the browser side only: the server still computes the abandoned request, so a fast-clicking user still costs
  full requests.
- **Action:** fold item 7 (badge) and item 3 into the navigation path. Fire `getting-started` only when the setup strip
  is visible. Measure fan-out per navigation with a Playwright HAR in `tests/e2e/test_perf_budgets.py`.

## Things checked and found fine

- The `/api/core/changes` head query uses the partial index (`ee_synced_seq_idx_001`) and answers 304 cheaply.
  Its fixed cost is the auth/session statements, which every request pays.
- Home's summary already moved its DAG-heavy compliance slice to a Postgres cache (`system_findings_cache`,
  single-flight via advisory lock, warmed nightly).
- `/api/core/metrics` counts in SQL rather than loading rows (`dashboard_routes.py:1139-1145`).

## Observations outside the brief

- `docker ps` on this host (2026-11-30) shows `workflow-engine-prod` running but **no `valkey-prod` container**, although
  `run_prod.sh` starts one and `prod.ini` names it for rate limits. Either prod predates design review S4's deploy, or
  the container stopped. With `[ratelimit] host` set and a password present, limited routes fail closed (503). The
  founder should check this. Not touched: production is out of scope.
