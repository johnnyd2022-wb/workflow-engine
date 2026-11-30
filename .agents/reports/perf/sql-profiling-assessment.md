# SQL profiling: architecture assessment (PERF-SQLPROF-00)

Author: sqlprof-00, 2026-11-30. Assessment only; no code, CI, config or schema changed.
Brief: `.agents/plans/sql-profiling.md` (MR !781), section 1 and deliverable 1.
Verified against `origin/main` at `64142830` (this branch adds only the brief), the live `bize_dev`
database (read-only `wb sql`), and the local and test Postgres catalogs. be-cache (`origin/feature/be-cache`
at `5efd1152`, MR !779) was read with `git show` and nothing here depends on it.

## Headline

1. **The pieces exist, but each one is narrow and they are separate.** Query counting is done 23 times: once
   in the perf test, once in a test helper, and 21 more times as ad-hoc listeners in single tests. Nothing in
   `app/` measures SQL. The only SQL tracing in the app is OTel `SQLAlchemyInstrumentor`, which is off in
   every environment (`grafana_data_enabled = false` in all three ini files).
2. **`bize_dev` `metrics.*` is the right store, and the baseline design is good.** It keeps a rolling median
   of the last 20 main runs, only main runs feed it, and it gates on query counts, never on timings.
   Keep all of that. What is missing is context: there is no per-fingerprint data, no dataset or cache or
   concurrency labels, no percentiles, and no DAG or non-HTTP rows.
3. **The perf test sees an empty org.** `/api/core/inventory` measures 21 queries and 22 ms in CI, while
   be-cache's 10x synthetic tenant measured 289 ms and 5.0 MB for the same call. Results are fixture-blind.
4. **Page tests measure only the HTML shell.** `test_page_perf_budget` counts the queries of the document
   request, not the XHRs its JS fires. Only 17 API routes are measured. The app has 180 GET API routes and
   61 core pages. In the first-cut map in section 4, 1 page is fully profiled, 25 partly and 35 not at all.
5. **The advisory signal has gone deaf.** Four "ratchet" budgets are breached on *every* run
   (`/api/core/hub/overview` 12 vs 11, `/api/core/system-findings` 22 vs 11, `/api/core/dashboard/summary`
   52 vs 44, `/api/crm/overview` 21 vs 15). 3,199 of 12,886 query rows are flagged over budget. A warning that
   always fires carries no information.
6. **CI perf is fully advisory today, though the docs say otherwise.** The test docstring says ceiling and
   baseline breaches "FAIL" (`tests/e2e/test_perf_budgets.py:9-16`), but both CI jobs are
   `allow_failure: true` (`.gitlab-ci.yml:406,429`). This matches the brief's "advisory first" rule, so keep
   it, but fix the docstring.
7. **`pg_stat_statements` is installed but not loaded anywhere.** The test PG 16.11 ships 1.10 with an empty
   `shared_preload_libraries`. CI's per-job `postgres:16` service can turn it on with one `-c` flag, without
   touching anyone else's database. The shared `:8401` container would need a restart, which is a founder call.
8. **Retention does not exist anywhere in `bize_dev`.** The `tia.test_lines` table is 5.2 GB of the 5.4 GB
   database, and it grew in six weeks. Per-execution SQL rows would repeat that, so the new tables must
   store aggregates per run and come with a pruning job.

---

## 1. Inventory of what exists

### 1a. SQLAlchemy event listeners and query counting

| Where | Event | What it really does | Scope |
|---|---|---|---|
| `app/core/domain/inventory_quantity_guard.py:141,182` | engine `before_execute` | Sets the `app.inventory_qty_guard` GUC for guarded quantity writes. It is a correctness guard, not a measurement, so leave it alone. | app, always on |
| `app/core/db/tenant_filter.py:81` | session `do_orm_execute` | Adds the tenant filter. It touches every ORM SELECT, so the profiler must not add a second listener here. | app, always on |
| `app/core/db/{tenant_flush_guard,site_guard,transfer_guard}.py` | session `before_flush` | Correctness guards. | app, always on |
| `app/core/db/__init__.py:55-67` | engine | `hide_parameters=True` (GL-S04): bound values never reach error text. The profiler must keep that promise. Pool: `pool_size=5`, `max_overflow=10`, `pool_timeout=30` (lines 49-52). The DSN is always TCP `host:port` (line 19), with no Unix-socket path. | app |
| `tests/e2e/test_perf_budgets.py:139-176` `instrument_performance` | Flask `request_started`/`request_finished` and engine `before_cursor_execute` | Counts statements per request on `g`, so it is thread-safe on the threaded dev server, and times the request on the server side. Records `(method, path)` to `queries` and `ms`. It has no per-statement duration, no fingerprint and no endpoint name: it keys by raw path. Shared by `perf_instrumentation` (`tests/e2e/conftest.py:608`) and `page_load_audit.py`. | E2E only |
| `tests/dag_traversal_helpers.py:438-461` `QueryCounter` | engine `after_cursor_execute` | Counts statements in a block. Used in `test_dag_traversal.py:715` (`< 50`, linear chain) and `test_inventory.py:961`. | unit |
| 21 ad-hoc listeners: `git grep before_cursor_execute tests/` | `before_cursor_execute` | Mostly **scaling assertions**: the count at N equals the count at 2N, as in `test_costing_transfer.py:197`, `test_costing_duty_today.py:236`, `test_costing_polish.py:130`, `test_costing_price_history.py:535`, `test_costing_readiness.py:379`, `features/planning/test_batches.py:693`, `test_material_adapter.py:416`, `test_home_sales_projection.py:99` (exactly 5), and `test_traceability.py:166` (bidirectional uses fewer queries than two traces). Some prove *no* query: `test_compliant_tools.py:278`, `test_compliant_dilution.py:596`, `openapi/test_token_reads_write_nothing.py:279`. | unit |
| be-cache `scripts/perf_cache_baseline.py:79` `QueryMeter` (not merged) | before/after `cursor_execute` | Counts statements and measures time spent in the driver. It is the only place SQL duration is measured, and it is engine-global, not per request. | script |

### 1b. Request tracing and observability

| Piece | File:line | Today |
|---|---|---|
| Request id | `app/observability/middleware.py:36-60` | `g.request_id` comes from a validated `X-Request-ID` header or else a uuid. It is bound to structlog contextvars with `route=request.endpoint`, `method`, `path` and `org_id`, and echoed on the response. **This is the correlation key the profiler should reuse.** |
| Access log and HTTP metrics | `middleware.py:63-88`, `metrics.py:60,108-119` | `duration_ms` per request goes to a structlog line and to the OTel counters and histogram `http.server.{requests,errors,duration_ms}` by `feature` and `route`. No SQL fields. |
| OTel Flask | `app/observability/tracing.py:17-70` | Requires `otel_enabled` **and** `grafana_data_enabled`. The sampler is `ParentBased(TraceIdRatioBased)`. |
| OTel SQLAlchemy and requests | `app/api/app_factory.py:116-126` | Same double gate. `grafana_data_enabled = false` in `local.ini`, `test.ini` and `prod.ini`, so **SQL spans are emitted nowhere** unless someone flips consent locally. `otel_enabled` is true locally, false in test and prod. |
| `@traced` spans | `tracing.py:97`, used at `dagtraversal.py:303` (`dag.traverse`), `temporal_dag_tracer.py:66` and the four auth routes | Named operation scopes. **This is the natural hook for non-HTTP profiling scopes.** |
| Concurrency model | `gunicorn.conf.py:36,49` | `gthread`, 2 workers × 4 threads, `preload_app=False` (one engine per worker). `app/` has no `threading`, `asyncio` or executor use (grep), so a contextvar collector is safe for each request thread. |
| Non-HTTP paths | `app/cli/maintenance.py:9` `warm-system-findings` (run by `deploy/systemd/workflow-stock-integrity.service:8` via `docker exec`); 56 CLI commands under `app/cli/`; Xero sync, which is in-request but long (backlog item 4) | No request context, so `g` is absent. The perf test's listener ignores these statements (`has_request_context()` guard). |

### 1c. perf-guardrails and budgets

| Piece | What it really does |
|---|---|
| `.claude/skills/perf-guardrails/SKILL.md` | Its doctrine is sound: gate on deterministic `queries`, put generous ceilings on timings, treat LCP as a tripwire. Calibration was done on an **empty org** (`budgets.json` `_doc`). |
| `tests/e2e/test_perf_budgets.py` | Measures 14 pages (`page.goto`, 3 samples) and 17 APIs (5 samples after a warm-up), plus `feature_measure.tastings`. It records the median `backend_ms`, the max `queries` and the median `lcp_ms`. Ceiling breaches fail; budget breaches warn; on an MR in CI, query baseline regressions over `max(1.25×median, median+2)` fail (`:197-245`). |
| `.agents/perf/budgets.json` | Defaults, plus three overrides with written `_why`. Advisory budgets are now always red (headline 5). |
| `tests/e2e/page_load_audit.py` and `test_page_load_audit.py` | Opt-in (`PAGE_LOAD_AUDIT=1`): cold and warm navigations of about 60 `APP_PAGES` plus costing and wine, recording TTFB, LCP, load time, request count, bytes and `document_queries` to `page_load_*`. **It already counts requests per page but does not attribute queries to them.** It ran 37 times on 2026-11-20 and 21, all local. |
| `scripts/perf_triage.py` | Local only, not in CI. Fuses `semgrep --config performance.yml` with the url_map from `e2e_coverage.py`, `budgets.json` and `metrics_db.latest_perf_run()` into a ranked checklist. Findings are attributed at area granularity (`AREA_ROUTE_PREFIXES`). |

### 1d. `scripts/metrics_db.py` and the `bize_dev` schemas (live, 2026-11-30)

`bize_dev` runs PG 18.6 on `127.0.0.1:8402` (container `workflow-engine-terraform-state-db-1`). The role
`bize_dev_rw` is **SELECT and INSERT only** (`metrics_db/grants.sql`) with `statement_timeout=15s`.

| Table | Columns (key) | Rows | Date range | Writer | Reader |
|---|---|---|---|---|---|
| `metrics.perf_runs` | commit_sha, branch, is_main, mr_iid, pipeline_id, job_id, source | 650 (100 main, 630 CI, 104 MRs, 416 commits) | 2026-09-29 → 2026-11-30 | `record_perf` (`metrics_db.py:427`) from `test_perf_budgets` | `latest_perf_run`, `perf_baseline` |
| `metrics.perf_results` | run_id, route, kind∈{api,page}, metric∈{backend_ms,queries,lcp_ms}, value, over_budget, over_ceiling | 31,232 (7.4 MB) | (per run) | same | `perf_baseline` view, `perf_triage.py` |
| `metrics.perf_baseline` (view) | route, metric, median, samples | 27 query rows, each with n=20 | last 20 main runs | — | `test_perf_budgets._baseline` |
| `metrics.page_load_runs` / `_samples` | label, source; samples hold route, cache∈{cold,warm}, sample, metrics jsonb | 37 / 3,400 | 2026-11-20 → 21 | `record_page_load` (`:458`) | nothing in code, only ad-hoc SQL and `tests/test_metrics_db.py` |
| `metrics.skill_runs` / `skill_outcomes` | skill ledger | 272 / 113 | 2026-07-17 → 11-24 | `skill_metrics.py` | `skill_metrics.py digest`, preflight |
| `metrics.market_indicators` | market research | 3 | — | `market_research_metrics.py` | same |
| `ci.pipelines` / `failed_jobs` | CI health | 641 / 287 | — | `scripts/ci_health.py` | `ci.cause_summary` view |
| `tia.*` (runs, tests, files, results, selections, test_lines) | test impact analysis | `test_lines` 24.6 M rows, **5.2 GB** | 2026-10-17 → 11-28 | `scripts/tia.py` in `relevant_tests` | `tia.py select` |

**Retention:** none, in any schema. There is no DELETE in `metrics_db.py` or `tia.py`, and the rw role
cannot delete in `metrics`. `data_stores` (`.gitlab-ci.yml:195`) only checks that the 7 tables exist.

### 1e. Benchmarks and load scripts

| Script | Status | What it measures |
|---|---|---|
| `scripts/perf_cache_baseline.py` (be-cache, !779) | not on main | A synthetic tenant seeded at `--scale` × Whistlebird's row counts in a private DB. Wall p50, p95 and p99, statements, driver time, Python CPU and bytes for Home's endpoints. Output is JSON on stdout, **not `bize_dev`**. |
| `scripts/perf_cache_load.py` (be-cache, !779) | not on main | Closed-loop load with N processes and one writer, across off, on, cold and outage scenarios, with `pg_stat_database` deltas. Output is JSON. |
| `.agents/reports/perf/2026-11-backlog.md` (be-cache) | not on main | 14 ranked hotspots measured at 10x. Use it as the expected findings for SWEEP. |
| Anything else on main | none | There is no load or benchmark script on main. The "benchmarked workflows" are the perf test, the page-load audit and the 23 query-count tests above. |

### 1f. Semgrep

| Item | Today |
|---|---|
| `.semgrep/rules/performance.yml` | Five Python rules (`sqlalchemy-query-in-for-loop`, `repository-get-in-for-loop`, `sqlalchemy-all-without-limit` (INFO, `backend*` paths only), `linear-search-in-sort-key`, `orm-relationship-access-in-loop` (four hard-coded attribute names)) and four JS rules. |
| CI | The `semgrep` job (`.gitlab-ci.yml:552-561`) runs `--config .semgrep/rules/ … --error`, which is **blocking on any finding at any severity**. The current result is 0 findings, held at zero by **34 `nosemgrep` suppressions** (20 query-in-loop, 7 all-without-limit, 7 relationship-in-loop). The image is unpinned (`semgrep/semgrep:latest`). |
| Tests | **The performance rules have no fixtures or tests.** Only `learned.yml` rules are tested (`semgrep_learned_rules` uses `.semgrep/fixtures/<id>/{vulnerable,fixed}.py` through `scripts/rule_candidates.py verify`). |
| Local | Semgrep 1.139.0 is on PATH. `perf_triage.py` shells out to it. |

### 1g. CI for performance

| Job | Runs on | Blocking? |
|---|---|---|
| `mr_perf` (`.gitlab-ci.yml:400`) | every MR | **advisory** (`allow_failure: true`). The baseline regression fails the job, but the job may fail. |
| `perf_baseline` (`:408`) | main | advisory. Records the baseline. |
| `semgrep` (performance rules included) | MR and main | **blocking** |
| `data_stores` (`:195`) | MR and main | blocking if `bize_dev` is reachable but its schema is wrong, skipped if unreachable |
| `perf_triage.py`, `page_load_audit` | — | not in CI |

### 1h. `pg_stat_statements` (checked, not enabled)

| Instance | Version | Available | Preloaded | Installed | Notes |
|---|---|---|---|---|---|
| Test and local `:8401` (`workflow-engine-test-db`, alpine) | 16.11 | 1.10 | no (`shared_preload_libraries` empty) | no | `track_io_timing=off`, `compute_query_id=auto`, `log_min_duration_statement=-1` |
| CI service `postgres:16` | 16 | yes (contrib in the official image) | no | no | per job; `command:` already passes `-c max_connections=200` (`:254`) |
| `bize_dev` `:8402` | 18.6 | 1.12 | no | no | metrics store, not a profiling target |
| Production | — | not checked, and must not be | — | — | out of scope |

---

## 2. Gap analysis against brief sections 2-8

| § | Requirement | Status | Why |
|---|---|---|---|
| 2 | Central instrumentation, no endpoint edits | **missing** | Listeners live only in tests; `app/` has none |
| 2 | Endpoint, method, request id | partial | The id is in `g.request_id` and `request.endpoint` exists, but the perf test keys by raw path |
| 2 | Queries per request | partial | E2E only, and only for measured routes |
| 2 | Per-statement and cumulative SQL time | missing | Only be-cache's script measures driver time, engine-wide |
| 2 | Normalised fingerprints, frequency, cost | missing | — |
| 2 | Pool acquisition wait | missing | No pool events are used. QueuePool has no wait hook (see 3a) |
| 2 | HTTP duration for correlation | covered | `middleware.py:68-71` and the perf test's server-side timing |
| 2 | Configurable, ~0 cost when off | missing | Nothing to configure. The OTel gate pattern in `app_factory.py:116` is the precedent |
| 2 | gthread and non-request correlation | partial | `g` is per thread, but non-request work is ignored |
| 2 | No params or credentials | covered by design | `hide_parameters=True`; statements are already parameterised, and `git grep 'text(f"'` finds hits only in migrations |
| 3 | Use the existing metrics DB | covered (store), partial (shape) | `metrics.perf_*` exists. The CHECKs limit `kind` and `metric` |
| 3 | Commit and version | covered | `provenance()` (`metrics_db.py:262`) |
| 3 | Dataset, workload, concurrency, config, cache state, transport | missing | No columns. `page_load_runs.label` is free text |
| 3 | p50, p90, p95, p99 | missing | Medians and maxes only |
| 3 | Per-fingerprint history | missing | — |
| 3 | Controlled retention | missing | None anywhere (headline 8) |
| 4 | Reuse existing workflows | partial | The perf test, the audit and 23 count tests exist, but they write to three places (DB, DB, asserts only) |
| 4 | All core pages and their backend requests | **missing** | Only the HTML is counted. 17 of 180 GET APIs (section 4) |
| 4 | DAG engine, non-HTTP, growing scale | missing | One linear-chain test (`< 50`). No scale sweep |
| 4 | Seeded dataset sizes | missing on main | Empty fixture org. be-cache's `seed(scale)` isn't merged |
| 4 | Cache hit vs DB | n/a on main | `app/core/cache/` is absent. Record `absent` until !779 lands. `system_findings_cache` (Postgres) is a cache that is already live: label its warm and cold state |
| 4 | Coverage inventory | missing | `e2e_coverage.py` maps routes to tests, not to profiling |
| 5 | Repeated fingerprints | missing | Needs fingerprints |
| 5 | Count grows with records or graph size | partial | The pattern exists in about 10 unit tests; nothing general |
| 5 | Slow queries, excessive SQL time | missing | — |
| 5 | `pg_stat_statements` | missing | Available but not loaded (1h) |
| 5 | Guarded `EXPLAIN (ANALYZE, BUFFERS)` | missing | Only a plain `EXPLAIN` in `test_changes_feed.py:361` |
| 6 | Baseline comparison | **covered for queries** | `perf_baseline` view plus the MR gate. Keep it |
| 6 | SQL, HTTP and CPU latency deltas | missing | Timings are recorded but never compared |
| 6 | N+1 deltas, commit attribution, ranking | partial | Commit is stored; `perf_triage` ranks static and budget data |
| 6 | Advisory, future enforcement | covered | Both jobs are `allow_failure` |
| 7 | Rules for loops, lazy loads, `.all()` | partial | They exist but are narrow, untested and silenced 34 times |
| 7 | Positive and negative tests | missing | — |
| 8 | Ranked report | partial | `perf_triage.py --markdown` |
| 8 | One command for the whole sweep | missing | — |
| 8 | No new dashboard | covered | Grafana is optional; markdown reports plus `bize_dev` suffice |

---

## 3. Proposed changes per slice

### 3a. CORE: central profiler (builds on `instrument_performance`, `g.request_id`, `@traced`, `metrics_db`)

- **New module `app/observability/sql_profile.py`**, registered from `app_factory.py` next to the OTel block, and
  only when `[observability] sql_profile = off|counts|full` (or the env var `BIZE_SQL_PROFILE`) is not `off`.
  When off, **no listener is attached**, so the cost is one config read at boot. That is the brief's "negligible
  when disabled", and it is better than a checked flag inside an always-on listener.
- **Collector in a `ContextVar`.** A request scope opens in `before_request`, reuses `g.request_id` and
  `request.endpoint`, and closes in `teardown_request`. `with sql_profile.operation("dag.traverse", **labels)`
  gives the same scope to CLI, DAG and test code. Extend `@traced` to open it, so `dag.traverse` and the
  temporal tracer get it for free. Nested scopes attribute statements to the innermost scope and roll them up.
  This is safe under gthread because every request is one thread and `app/` spawns no threads (1b).
- **Events:** `before_cursor_execute` and `after_cursor_execute` (timing and the `executemany` flag), plus
  `handle_error`. Every handler is wrapped in `try/except` and logs once at debug, so a profiler fault never
  fails a request. Never read `parameters`.
- **Fingerprint:** normalise `statement` (strip literals, collapse `IN (…)` and `__[POSTCOMPILE_*]` expansions
  and `VALUES` lists, squash whitespace), then sha1 it to 16 hex characters. Store the normalised text once per
  fingerprint. Statements are already parameterised, but normalising literals as well guards future raw SQL.
- **Pool wait:** QueuePool has no wait event. In `full` mode, wrap `engine.pool._do_get` with a timer (a private
  API, pinned and tested), and also record `pool.checkedout()` at checkout as a saturation gauge. Mark this
  "where practical", as the brief does. If the wrapper breaks on an upgrade, it degrades to the gauge.
- **Sinks:** (1) the access-log line gains `sql_count` and `sql_ms`, so it is visible in Loki at no extra cost;
  (2) an in-process aggregate per (scope, fingerprint) that the sweep harness flushes to `bize_dev` through
  `metrics_db`. **The app never connects to `bize_dev`.** Only tests and scripts write there, as they do today.
- **Consolidate:** `instrument_performance` becomes a thin consumer of the collector, keeping the same
  `REGISTRY` API, so `page_load_audit` keeps working. `QueryCounter` and the 21 ad-hoc listeners move to one
  `tests/sql_profile_helpers.py::count_queries()` fixture over the same collector. This can be one mechanical MR
  later; the assertions stay exactly as strong.
- **Schema (draft DDL, not a migration).** It extends `metrics_db/schema.sql`, keeps `perf_runs` and
  `perf_results` as they are, and keeps the existing baseline semantics.

```sql
-- Run context: equivalence keys for fair comparison (brief §3, §9).
ALTER TABLE metrics.perf_runs
  ADD COLUMN IF NOT EXISTS suite        text NOT NULL DEFAULT 'perf_budgets',   -- perf_budgets | sweep | dag_scale | load
  ADD COLUMN IF NOT EXISTS dataset      text NOT NULL DEFAULT 'fixture',        -- fixture | synthetic-1x | synthetic-10x ...
  ADD COLUMN IF NOT EXISTS dataset_rows jsonb,                                  -- {"inventory_items": 4670, ...} counts only
  ADD COLUMN IF NOT EXISTS concurrency  integer NOT NULL DEFAULT 1,
  ADD COLUMN IF NOT EXISTS cache_state  text NOT NULL DEFAULT 'absent'
        CHECK (cache_state IN ('absent','off','cold','warm','mixed')),
  ADD COLUMN IF NOT EXISTS db_transport text NOT NULL DEFAULT 'tcp' CHECK (db_transport IN ('tcp','unix')),
  ADD COLUMN IF NOT EXISTS config       jsonb;                                  -- pool sizes, profile mode, PG version

-- New kinds and metrics on the existing table (widen the CHECKs; old rows stay valid).
--   kind   += 'dag', 'op'
--   metric += 'sql_ms','http_p50_ms','http_p90_ms','http_p95_ms','http_p99_ms','sql_p95_ms',
--             'cpu_ms','bytes','pool_wait_ms','repeat_max'

CREATE TABLE IF NOT EXISTS metrics.sql_fingerprints (
    fingerprint text PRIMARY KEY,               -- 16-hex sha1 of normalised SQL
    normalized  text NOT NULL,                  -- literals stripped; never parameters
    first_seen  timestamptz NOT NULL DEFAULT now()
);

-- Aggregated per run x scope x fingerprint, never per execution.
CREATE TABLE IF NOT EXISTS metrics.sql_profile (
    run_id       bigint NOT NULL REFERENCES metrics.perf_runs (id) ON DELETE CASCADE,
    scope        text   NOT NULL,               -- endpoint ('core.inventory_list') or op ('dag.traverse')
    kind         text   NOT NULL CHECK (kind IN ('api','page','dag','op')),
    fingerprint  text   NOT NULL REFERENCES metrics.sql_fingerprints,
    scopes_seen  integer NOT NULL,              -- how many requests/ops of this scope ran
    calls        integer NOT NULL,
    max_per_scope integer NOT NULL,             -- the N+1 signal
    total_ms     double precision NOT NULL,
    p50_ms double precision, p95_ms double precision, max_ms double precision,
    PRIMARY KEY (run_id, scope, fingerprint)
);
CREATE INDEX IF NOT EXISTS sql_profile_fp ON metrics.sql_profile (fingerprint, run_id DESC);
```

- **Retention:** keep `perf_runs` and `perf_results` forever (small: 7 MB in 2 months). For `sql_profile`, keep
  main runs for 180 days and MR or local runs for 30 days, using a `metrics_db.py prune` command run as
  `bize_dev_admin`. The rw role stays append-only. Estimate: about 150 scopes × 25 fingerprints ≈ 4k rows per
  sweep run.

### 3b. SWEEP: coverage harness (builds on `test_perf_budgets`, `page_load_audit`, `APP_PAGES`, `perf_cache_baseline.seed`)

- **Pages and their XHRs:** extend `page_load_audit.measure_page` (it already navigates every `APP_PAGES` entry
  with the right subscriptions and roles) to record every same-origin XHR the page fires: listen for
  `page.on("request")` and join to server scopes by `X-Request-ID`. Set the header on each client request with
  a route handler; the middleware accepts safe ids (`middleware.py:28`). This replaces the static map in
  section 4 with ground truth and needs no new fixtures.
- **APIs:** take each measured XHR's `(endpoint, query string)` from the run itself instead of hand-listing
  `measure.api`. Keep `budgets.json` as the gate list and let the sweep be the discovery list.
- **Datasets:** `fixture` (today's CI) and `synthetic-10x`. Lift `seed(scale)` from `perf_cache_baseline.py`
  once !779 merges. Until then, use a seeder in `tests/factories.py` with the same row ratios. Private DB only
  (`PYTEST_XDIST_WORKER=<x>`).
- **DAG scale:** a parametrised pytest module over the `dag_traversal_helpers` builders (they already build
  linear, fan-in and fan-out graphs), at depth {5, 20, 80}, fan-out {2, 8}, executions {10, 100, 1000} and lots
  {100, 1k, 5k}. Each operation runs under `sql_profile.operation(...)`: traverse forward and backward, temporal
  trace, execution create, `complete_step` (consumption and outputs), FIFO consumption, both reconciliation
  paths, the stocktake reconcile, `system_findings_cache.get_or_compute` cold and warm, and `warm-system-findings`
  through the CLI runner.
- **Cache state:** write `absent` on main today. Write `cold` and `warm` for `system_findings_cache` by
  clearing its row first. Read `app/core/cache` once !779 lands.
- **One command:** `uv run workflow perf sweep [--dataset 10x] [--suite pages,api,dag]` runs a private DB, seed,
  run, flush to `bize_dev` and `perf_triage --markdown` in sequence. Hub pages go in only if !777 has merged.
- **Coverage output:** generated from the run, page → XHRs → scope → profiled yes or no, in the same form as
  section 4, and written to `.agents/reports/perf/sql-sweep-<date>.md`.

### 3c. DETECT: analysis and report (builds on `perf_baseline`, `_baseline_regression`, `perf_triage.py`)

- **Keep** the query-count baseline gate exactly as it is: last 20 main runs, MRs only, 25% or +2. Add
  `suite`, `dataset` and `cache_state` to the view's partition so 10x runs never mix with fixture runs.
- **New signals**, all advisory, with thresholds in a new `detect` block of `budgets.json`:
  - **Repeat:** `max_per_scope ≥ 5` for one fingerprint inside one scope is an N+1 *candidate*, labelled
    "candidate", not "defect".
  - **Scaling:** the slope of statements against dataset rows or graph size between two dataset tiers. A slope
    above 0 for a list endpoint is the general form of the 10 existing "count stays flat" unit tests.
  - **Slow:** `p95_ms` per fingerprint over a threshold; `sql_ms` share of `backend_ms` over 60%.
  - **Regression:** per fingerprint and per scope against the main baseline. Timings are compared only within
    the same dataset and machine class, and reported, never gated, as the existing doctrine says.
- **`pg_stat_statements`:** use it only in the sweep's private Postgres. For CI, add
  `-c shared_preload_libraries=pg_stat_statements -c track_io_timing=on` to the `postgres:16` service `command`
  of the perf jobs only. Locally, use a throwaway container on another port, never the shared `:8401`. Take a
  snapshot before and after the run and diff `calls`, `total_exec_time` and `shared_blks_*` by `queryid`.
- **Guarded `EXPLAIN (ANALYZE, BUFFERS)`:** a helper that accepts only fingerprints whose normalised text
  starts with `SELECT` or `WITH … SELECT` with no `FOR UPDATE` and no data-modifying CTE, runs inside
  `BEGIN READ ONLY … ROLLBACK` with `SET LOCAL statement_timeout='2s'`, refuses unless the DSN's database
  name has a private `_<worker>` suffix, and re-binds parameters only from the sweep's synthetic seed. It is a
  developer tool, run for the top N fingerprints and never in CI.
- **Report:** extend `perf_triage.py` (do not write a second reporter) with sections for top scopes by
  `total sql_ms × call frequency`, top fingerprints, N+1 candidates, baseline deltas with commits, and the
  coverage gaps. Fix the stale `budgets.json` ratchets as part of this slice. Recalibrate them per the SKILL
  procedure, not by hand-raising numbers, so that "over budget" means something again.

### 3d. SEMGREP (builds on `performance.yml`, `semgrep_learned_rules` and its fixture layout)

- First, **test the existing rules**: add `.semgrep/fixtures/<rule-id>/{vulnerable,fixed}.py` for each of the
  five Python rules, and extend `rule_candidates.py verify` (or add a sibling job) to cover `performance.yml`.
  Today a broken rule silently goes to 0 findings, and the rule file's own comments record two cases where that
  happened.
- **Audit the 34 suppressions** against SWEEP's runtime data: a suppressed loop whose scope shows
  `max_per_scope ≥ 5` is a real N+1 the suppression hides.
- **Candidate rules**, each kept only if it fires with no more than about one false positive per real hit on
  `app/`:
  - `sqlalchemy-query-in-comprehension` (the for-loop rule misses `[repo.get(x) for x in ids]`);
  - `db.get(...)` or `session.get` inside a loop;
  - widen `orm-relationship-access-in-loop` from four hard-coded names to relationship names generated from the
    models, in a generated rule file.
  - **Leave out:** the general lazy-load rule (it needs type information Semgrep lacks) and widening
    `.all()`-without-limit beyond `backend*` (high noise; runtime `bytes` and scaling cover it better).
- **Severity:** the CI job uses `--error`, so any new WARNING rule blocks merges on its first day. New rules
  ship as INFO, or with `--severity ERROR` excluded, until they have soaked. That keeps the brief's "useful
  signal" bar honest. Pin the image (`semgrep/semgrep:1.139.0`) in the same MR.

---

## 4. First-cut coverage inventory

**Method:** a static script (not committed) reads `app.url_map`, follows each page's `render_template`
through `extends` and `include`, collects the JS each template loads, and extracts `/api/…` literals and
`CoreAPI.<method>` calls resolved through `core-api.js`. It is a superset: it includes reads behind clicks.
Obvious write endpoints (lodge, upload, commit, sync and similar) are filtered out. Pages that use another
API client (most of CRM) show "none found", and SWEEP's runtime capture replaces this table. **Every page shell**
also fires `/api/core/system-findings` (sidebar badge), `/api/core/changes` (LiveSync poll every 3-15 s),
`/auth/me` and `/org`. All four are measured except `/api/core/changes`.

"HTML doc queries" means *gated* (`test_perf_budgets`, CI, fixture org) or *opt-in audit* (`page_load_audit`,
local only, document request only). "Profiled" means the HTML is gated and every read it fires is in
`measure.api`. Even then it is profiled on the empty fixture only, with bare GETs (for example `/api/core/inventory` without
`view=compact`).

| Page | HTML doc queries | Backend reads its JS fires (static, first cut) | Reads in `measure.api` | Status |
|---|---|---|---|---|
| `/core` | gated | `c…/capture-context`, `…/costing`, `…/entities/inventory_item`, `…/evidence`, `…/evidence/config`, `…/evidence/list` +9 | 5/15 | partial |
| `/core/dashboard` | gated | `…/dashboard/summary`, `…/getting-started` | 1/2 | partial |
| `/core/getting-started` | opt-in audit | `…/getting-started` | 0/1 | not profiled |
| `/core/go-live` | opt-in audit | `…/go-live`, `…/opening-stock` | 0/2 | not profiled |
| `/core/processes` | gated | `…/entities/process`, `…/processes` | 1/2 | partial |
| `/core/flows` | gated | `…/entities/process`, `…/executions`, `…/inventory`, `…/inventory/trace-backward`, `…/inventory/wastage`, `…/processes` | 4/6 | partial |
| `/core/flows/create/*` (8 wizard steps) | opt-in audit | `…/inventory`, `…/process-docs`, `…/processes` | 2/3 | partial |
| `/core/flows/create/start` | opt-in audit | none found statically | 0/0 | not profiled |
| `/core/flows/create/template-catalog` | gated | `…/process-templates`, `…/process-templates/starter-packs` | 1/2 | partial |
| `/core/flows/batches/start` | neither | `…/executions`, `…/inventory`, `…/inventory/expired-materials`, `…/processes`, `…/metrics`, `…/evidence*` +6 | 4/12 | partial |
| `/core/inventory/view` | gated | `…/costing`, `…/entities/inventory_item`, `…/holds`, `…/inventory`, `…/recalls`, `…/recalls/by-case` | 1/6 | partial |
| `/core/inventory/live` | opt-in audit | same bundle as `/core` | 5/15 | partial |
| `/core/inventory/add` | opt-in audit | none found statically | 0/0 | not profiled |
| `/core/inventory/add/manual` | opt-in audit | `…/costing`, `…/inventory` | 1/2 | partial |
| `/core/inventory/add/csv` | opt-in audit | `…/costing` | 0/1 | not profiled |
| `/core/inventory/add/barcode` | opt-in audit | `…/costing`, `…/inventory`, `…/inventory/barcode` | 1/3 | partial |
| `/core/inventory/dispose` | gated | `…/inventory`, `…/inventory/wastage` | 2/2 | **profiled** |
| `/core/inventory/dispose/confirm` | gated | `…/inventory/wastage` | 1/1 | profiled |
| `/core/executions/live` | gated | same bundle as `/core` | 5/15 | partial |
| `/core/executions/<id>/steps/<id>/record` | neither | none found statically | 0/0 | not profiled |
| `/core/notifications` | opt-in audit | `…/attention`, `…/cases/source-status` | 0/2 | not profiled |
| `/core/record` | opt-in audit | `…/record-options` | 0/1 | not profiled |
| `/core/people` | opt-in audit | `/org/roles`, `/org/users` | 1/2 | partial |
| `/core/planner` | opt-in audit | `…/planner/cover`, `…/planner/demands`, `…/planner/targets` | 0/3 | not profiled |
| `/core/planner/board` | opt-in audit | `…/planner/batches`, `…/planner/capacity`, `…/planner/capacity/sites`, `…/planner/demands`, `…/planner/material-assessments`, `…/planner/workflows` | 0/6 | not profiled |
| `/core/settings` | gated | none found statically | 0/0 | partial |
| `/core/integrations` | opt-in audit | none found statically | 0/0 | not profiled |
| `/core/ai-assistants` | opt-in audit | `…/mcp/grants`, `…/mcp/settings` | 0/2 | not profiled |
| `/core/sites` | opt-in audit | `…/sites`, `…/sites/settings`, `…/stock-locations` | 0/3 | not profiled |
| `/core/site-transfers` | opt-in audit | `…/site-transfers` | 0/1 | not profiled |
| `/core/stocktake` | opt-in audit | `…/stock-position`, `…/stocktake-settings`, `…/stocktakes` | 0/3 | not profiled |
| `/core/suppliers` | opt-in audit | none found statically | 0/0 | not profiled |
| `/core/sourcemap` | gated | `…/entities`, `…/entities/activity`, `…/executions`, `…/inventory`, `…/inventory/expired-materials`, `…/inventory/out-of-stock` +7 | 5/13 | partial |
| `/core/tasks/configuration` | opt-in audit | none found statically | 0/0 | not profiled |
| `/core/cases`, `/core/cases/new` | opt-in audit | none found statically | 0/0 | not profiled |
| `/core/cases/<id>` | neither | `…/evidence`, `…/recalls`, `…/recalls/by-case` | 0/3 | not profiled |
| `/core/contracts` | opt-in audit | `…/contract-customers`, `…/contract-orders` | 0/2 | not profiled |
| `/core/contracts/materials` | opt-in audit | `…/contract-customers` | 0/1 | not profiled |
| `/core/contracts/<id>` (+ portal-sharing) | neither | `…/contract-orders/<id>/lines`, `…/batches`, portal invites | 0/6 | not profiled |
| `/core/costing/{costs,margins,purchases,rules}` | opt-in audit | `…/costing`, `…/costing/margins`, `…/costing/purchases`, `…/costing/rules` | 0/4 | not profiled |
| `/crm` | gated | none found statically (CRM client) | 0/0 | partial |
| `/crm/customers`, `/crm/customers/<id>` | opt-in audit / neither | none found statically | 0/0 | not profiled |
| `/crm/tasks` | gated (feature_measure) | `crm…/tasks`, `crm…/tastings` | 1/2 | partial |
| `/crm/analytics`, `/crm/matching` | opt-in audit | none found statically | 0/0 | not profiled |
| `/crm/configuration` | opt-in audit | `c…/nz-alcohol/abv-rules`, `c…/overview`, `c…/profile` | 1/3 | partial |
| `/crm/excise` | opt-in audit | `c…/nz-alcohol/excise`, `…/excise/periods`, `…/excise/position`, `c…/overview` | 1/4 | partial |
| `/compliant` | gated | none found statically | 0/0 | partial |
| `/compliant/nz-alcohol` | opt-in audit | `c…/overview` | 1/1 | partial |
| `/compliant/nz-alcohol/configuration` | opt-in audit | `c…/nz-alcohol/abv-rules`, `c…/overview`, `c…/profile` | 1/3 | partial |
| `/compliant/nz-alcohol/customs` | opt-in audit | `…/excise`, `…/excise/periods`, `…/excise/position`, `c…/overview` | 1/4 | partial |
| `/compliant/nz-alcohol/customs/records` | opt-in audit | `c…/core-sources`, `c…/overview`, `c…/records` | 1/3 | partial |
| `/compliant/nz-alcohol/customs/settings` | opt-in audit | `…/excise/{categories,periods,position,products,rates,settings}`, `…/stocktake-settings` | 0/7 | not profiled |
| `/compliant/nz-alcohol/customs/stock` | opt-in audit | `…/excise/cca-period-review`, `…/premises`, `…/inventory`, `…/stock-locations`, `…/stock-position`, `…/stocktakes` | 1/6 | partial |
| `/compliant/nz-alcohol/customs/transfers` | opt-in audit | `…/cca-destinations`, `…/cca-transfers` | 0/2 | not profiled |
| `/compliant/nz-alcohol/food-registrations` | opt-in audit | `c…/food-registrations`, `…/coverage` | 0/2 | not profiled |
| `/compliant/nz-alcohol/food-safety` (+ `/checks`) | opt-in audit | `c…/np3-audit`, `c…/verification`, `…/actions`, `…/registration` | 0/4 | not profiled |
| `/compliant/nz-alcohol/licensing` | opt-in audit | `c…/licensing`, `…/licences`, `…/log`, `…/managers`, `c…/records` | 0/5 | not profiled |
| `/compliant/nz-alcohol/premises` | opt-in audit | `…/cca-coverage`, `…/cca-licences`, `…/premises` | 0/3 | not profiled |
| `/compliant/nz-alcohol/wine` | opt-in audit | `c…/wine`, `…/export/consignments`, `…/export/eligibility`, `…/lots`, `…/problems`, `…/records` | 0/6 | not profiled |
| `/compliant/tools` | gated | `c…/tools/*` | 0/1 (dilution POST measured) | partial |

`…` stands for `/api/core`, `c…` for `/api/compliant` and `crm…` for `/api/crm`. Totals over the 61 audited pages:
**1 profiled, 25 partial, 35 not profiled**. Rows marked "neither" (detail and start pages that no perf list visits) and the gated `/core/inventory/dispose/confirm` sit outside those 61. Excluded
on purpose: public and auth pages (`/pricing`, `/privacy`, `/terms`, `/portal*`, `/oauth/authorize`,
`/invite/<token>`), because they are not core app pages. The portal is a separate surface and needs a decision.
Hub pages are excluded until !777 merges.

### Existing benchmarked workflows (to reuse, not rebuild)

| Workflow | Where | Records to | Reuse in SWEEP as |
|---|---|---|---|
| 14 pages + 17 APIs + tastings, budgets and baseline | `tests/e2e/test_perf_budgets.py` | `perf_runs` / `perf_results` | the gated core, unchanged |
| ~60-page cold and warm browser audit | `tests/e2e/test_page_load_audit.py` | `page_load_*` | the page and XHR driver |
| 10 flat-count scaling tests (costing ×7, planning ×2, inventory) | listed in 1a | assertions only | DAG and list scale cases, plus fixtures |
| DAG linear traversal and bidirectional trace | `test_dag_traversal.py:715`, `test_traceability.py:166` | assertions only | DAG scale seeds |
| be-cache baseline and load (Home endpoints, 1x and 10x, concurrency) | `scripts/perf_cache_*.py` (!779) | JSON only | `dataset=synthetic-10x` and `suite=load` once merged |

### DAG engine and non-HTTP operations

| Operation | Entry point | Profiled today |
|---|---|---|
| Graph load and traversal | `dagtraversal.py:304` `traverse` (`@traced`) | partial: one linear chain, count `< 50` |
| Temporal trace | `temporal_dag_tracer.py:66` | not profiled |
| Bidirectional trace | `/api/core/inventory/trace*`, `/api/core/sourcemap/trace` | partial: count compared, no scale |
| Execution create | `execution_repo.py:61`, `execution_routes.py:289` | not profiled |
| Step completion (consume and produce) | `execution_repo.py:328`, `execution_routes.py:622` | not profiled |
| FIFO and lot consumption | `inventory_repo.py:415,545` | not profiled |
| Reconciliation (addition, execution, reduce-only) | `reconciliation/service.py:379,513,706` | not profiled |
| Stocktake reconcile | `inventory/stocktake.py:580` | not profiled |
| Sales traceability reconcile | `crm/services/sales_traceability_service.py:36` | not profiled |
| Readiness, expiry and validation (system checks) | `corechecks.py:119` `run_all_checks`, `system_findings_cache.py:296` | partial: through `/api/core/system-findings` and the summary, fixture org |
| Costing flows and readiness | `features/costing/*` | partial: 7 flat-count tests |
| Planning catalogue and material assessment | `features/planning/*` | partial: 2 flat-count tests |
| Event writes | `app/core/utils/emit_event.py:16` | not profiled |
| Nightly `warm-system-findings` (**non-HTTP**) | `app/cli/maintenance.py:9`, systemd unit | not profiled; invisible to today's listener |
| Xero full and incremental sync (long, in-request) | `crm/routes/oauth_routes.py`, `crm_service.py` | not profiled; needs mocks for Xero |

---

## 5. Risks and open questions for the founder

| # | Topic | Risk | Proposal | Founder call? |
|---|---|---|---|---|
| R1 | Overhead when on | Two Python callbacks per statement plus normalisation. A 44-statement summary adds about 0.5-1 ms (estimate). | `counts` mode does no normalisation; `full` normalises once per distinct statement string using an LRU memo. Measure both in CORE's tests. | no |
| R2 | Overhead when off | none if no listener is attached | config is read once at boot; test that `engine.dispatch` has no profiler listeners when off | no |
| R3 | Should the profiler ever run in **production**? | log volume; any prod-side data | Default: never in prod. Allow `counts` mode only (two numbers on the access log) if you want it later. | **yes** |
| R4 | Storage growth | `tia.test_lines` shows unbounded growth (5.2 GB in 6 weeks) | aggregated rows only, plus `prune` with 180 and 30 day windows (3a) | **yes**, for the windows; and separately whether `tia` gets a retention policy (out of scope here) |
| R5 | Tenant data in fingerprints | Statement text is parameterised, but a future raw `text(f"…")` could inline a name or id | normalise all literals; a unit test feeds a statement with a quoted email and a UUID and asserts both are stripped; store no parameters; `dataset_rows` holds counts only | no |
| R6 | gthread correlation | A contextvar per request thread is safe. A risk appears only if code later uses a thread pool (statements then fall outside the scope). | Statements outside any scope go to an `unscoped` bucket that is counted and reported, never dropped silently | no |
| R7 | `pg_stat_statements` on the shared `:8401` | Enabling it needs a restart that kills every agent's test run | Use the CI service flag and a throwaway local container. Leave `:8401` untouched. | **yes**, if you want it on `:8401` |
| R8 | Pool-wait measurement | relies on the private `QueuePool._do_get` | `full` mode only; pinned by a test; falls back to the checkout gauge | no |
| R9 | Equivalent comparisons | CI runners differ; timings on different hardware are noise | the baseline is partitioned by suite, dataset and cache state; timings stay advisory forever unless you decide otherwise | no |
| R10 | Stale ratchet budgets (headline 5) | the advisory channel reads as noise | recalibrate in DETECT per the SKILL procedure | no (procedure exists) |
| R11 | Portal pages | not core, but customer-facing | include them in SWEEP? | **yes** |

No question blocks CORE. R3, R4 and R7 shape later slices.

## 6. Revised slice estimates and order

| Slice | Was | Now | Change |
|---|---|---|---|
| CORE | after 00 | after 00, **M** (about 2 sessions) | It includes the schema extension, `metrics_db` writers and the consolidation of `instrument_performance`. The migration of the 21 ad-hoc test listeners is a follow-up within CORE, optional. |
| SWEEP | after CORE | after CORE, **L** (about 3-4 sessions) | This is the largest slice: XHR capture, a 10x seeder (blocked on !779 for reuse, otherwise a factory copy), and the DAG scale module. It could split into SWEEP-pages and SWEEP-dag. |
| DETECT | after SWEEP | after SWEEP, **M** | It includes recalibrating the stale budgets and the CI `pg_stat_statements` flag (CI file change). |
| SEMGREP | after 00 | **split**: tests for the existing rules can start now (**S**); new rules and the suppression audit need SWEEP data (**S-M**) | Notes updated; `depends_on` adds SWEEP for the rules part. |
