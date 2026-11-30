# SPEC: sql-sweep
status: approved-unattended
name: SQL profiling sweep: every page and its XHRs, the APIs they call, and the DAG engine at growing scale
slug: sql-sweep
wb: PERF-SQLPROF-SWEEP
brief: `.agents/tmp/briefs/sqlprof-sweep-20261130.md`; founder brief section 4 in `.agents/plans/sql-profiling.md`
design: assessment section 3b (`.agents/reports/perf/sql-profiling-assessment.md`, MR !781)

## Description

One command, `uv run workflow perf sweep [--dataset fixture|10x] [--suite pages,api,dag]`, that:

1. creates a **private** test DB (`workflow-engine-test_sqlsweep`), migrates it with alembic, and never
   touches the shared `:8401` DB;
2. runs the selected suites under the central profiler (`app/observability/sql_profile.py`, `full` mode);
3. flushes one `metrics.perf_runs` row per suite to `bize_dev` with its run context
   (suite, dataset, dataset_rows, cache_state, db_transport, config) through `metrics_db.record_sql_profile`;
4. writes the coverage inventory `.agents/reports/perf/sql-sweep-<date>.md` and prints a summary.

Suites:

- **pages** (`tests/e2e/test_page_load_audit.py` in sweep mode): every `APP_ROUTES` entry plus the seeded detail,
  control, record and wizard pages, plus the core pages the audit list was missing (Hub, `/core/tasks`,
  `/crm/tastings`, `/compliant/nz-alcohol/np3-audit`). Each navigation tags every same-origin request with its own
  `X-Request-ID` (Playwright route handler); the server side records the profiler scope for that id. The join gives
  page → request → endpoint scope → statements / SQL ms.
- **api**: every same-origin GET XHR the pages suite discovered (one URL per endpoint + path), plus the GET
  entries of `budgets.json` `measure.api`, replayed 5 times each with the signed-in session, so percentiles mean
  something. Writes (non-GET XHRs) are listed, never replayed. `budgets.json` stays the gate list; the sweep is the
  discovery list. The api suite needs the pages suite's discovery, so selecting `api` runs `pages` first.
- **dag** (`tests/test_sql_sweep_dag.py`): DAG and non-HTTP operations, each inside
  `sql_profile.operation("dag.<op>[<size>]")`, over graphs built with the `tests/dag_traversal_helpers.py`
  repositories: forward and backward traversal, temporal trace, bidirectional trace, execution create and ready-step
  resolution, step completion (consumption + outputs), FIFO consumption, reconciliation via addition, via execution
  and reduce-only, stocktake reconcile, sales traceability reconcile, the checks runner (readiness, expiry,
  validation), `system_findings_cache.get_or_compute` cold and warm, `prewarm`, event emission, and the
  `warm-system-findings` CLI through click's runner (sweep mode only: it walks every active org).

Datasets: `fixture` (the e2e org as CI sees it) and `10x` (be-cache's `perf_cache_baseline` row ratios × 10, seeded
into the signed-in e2e org through a `seed_rows()` split of that script's `seed()`).

DAG sizes: the default size (depth 5, fan-out 2, 10 executions, 100 lots) runs in normal CI so the module cannot
rot; `SQL_SWEEP_DAG_SIZES=full` adds depth {20, 80}, fan-out {8}, executions {100, 1000} and lots {1000, 5000}.

Cache state is recorded honestly: the sweep forces `BIZE_CACHE_ENABLED=0`, so pages/api runs are `off`; DAG
operations that measure the system-findings cache record `cold` and `warm` as separate scopes. DB transport is read
from the configured DSN (`tcp` today; there is no Unix-socket path).

## Profiler API change (additive)

`sql_profile.collector()` — a context manager that receives every scope closed while it is open into its **own**
aggregate (same shape as `snapshot()`), plus, optionally, one row per request scope (request id, endpoint, kind,
method, statements, SQL ms, duration). Why: the existing aggregate is process-global and `instrument_performance`
resets it at module teardown, and it drops request ids, which the XHR join needs. Nothing existing changes:
`snapshot()`, `reset()`, `operation()` and the modes behave as before.

## Acceptance criteria

- AC1: `collector()` receives scopes closed while open, including nested op scopes and the unscoped bucket, and
  stops receiving after exit; the global aggregate is unaffected by it. Request rows carry the `X-Request-ID`.
- AC2: with the profiler off, `collector()` is a no-op and attaches nothing.
- AC3: the pages suite in sweep mode records, for every visited page, every same-origin request with its request id,
  resource type, method, status, and the joined server scope (endpoint, statements, SQL ms).
- AC4: the api suite replays only GETs and lists every non-GET as "observed, not replayed".
- AC5: the DAG module profiles every operation named above at the default size in CI, and each one's scope shows at
  least one statement.
- AC6: `workflow perf sweep` refuses to run when `ENVIRONMENT` is `production`, always uses the private DB, and
  passes `PYTEST_XDIST_WORKER` to every child.
- AC7: the coverage inventory is generated from the run (not hand-written) and lists pages → XHRs → scope →
  profiled, the DAG operations, the reused workflows, and what is missing and why.
- AC8: run context written to `bize_dev` uses `record_sql_profile` with a sweep suite name; no schema change.
- AC9: no app behaviour change outside the profiler's additive API.

## Out of scope

DETECT (ranking, N+1 thresholds, regressions), Semgrep, `pg_stat_statements`, fixing any hotspot found, `terraform/`.

## Assumptions (unattended)

- A1: suites `pages` and `api` are recorded as separate runs (`sweep-pages`, `sweep-api`) and DAG as `dag_scale`,
  because one endpoint scope must not mix page-driven calls with replays.
- A2: the `10x` dataset seeds into the e2e org rather than logging in as a separate synthetic org, so every page
  visit and fixture keeps working unchanged.
- A3: the sweep runs with be-cache forced off, so numbers are Postgres-backed and comparable. A cache-on sweep
  (`cold`/`warm` runs) is a follow-up; this MR records `cache_state=off` and says so.
- A4: portal pages (assessment R11) stay excluded pending the founder's call.
