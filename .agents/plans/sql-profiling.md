# Plan: SQL performance profiling and regression detection

Status: founder brief, queued 2026-11-30. Nothing is built yet. The work is tracked on the wb board (area `PERF`)
as five tasks in order:

| wb id | Slice | Brief sections |
|---|---|---|
| `PERF-SQLPROF-00` | Architecture assessment: existing capabilities, gaps and proposed changes, written down before any code | 1, deliverable 1 |
| `PERF-SQLPROF-CORE` | Central SQLAlchemy profiler (off by default, near-zero cost when off) persisted to the local metrics DB | 2, 3, 9 |
| `PERF-SQLPROF-SWEEP` | One profiling sweep over every benchmarked workflow, every core page with its backend requests, and the DAG engine at growing scale, plus the coverage inventory | 4 |
| `PERF-SQLPROF-DETECT` | N+1 and slow-query detection, baseline regression comparison and the ranked report (advisory only) | 5, 6, 8 |
| `PERF-SQLPROF-SEMGREP` | SQLAlchemy anti-pattern rules with positive and negative tests, only where the signal is useful | 7 |

**Assessment (PERF-SQLPROF-00, 2026-11-30):** `.agents/reports/perf/sql-profiling-assessment.md` covers the
inventory, gap analysis, per-slice proposals with draft DDL, the coverage inventory, risks and revised estimates.
Read it before starting CORE.

## Orchestrator notes for whoever builds this (Sauron, 2026-11-30)

These notes point at things that already exist on `main`. Section 1 asks the builder to verify them, not take them
on trust:

- **Local metrics DB:** this is `bize_dev` on `:8402` (memory `project_bize_dev_metrics_db`), accessed through
  `scripts/metrics_db.py`. Its `metrics` schema already has `perf_runs`, `perf_results`, `perf_baseline`,
  `page_load_runs` and `page_load_samples`. The `tia` schema (test impact analysis) and the `ci` schema also
  live there. Extend these; don't add a parallel store.
- **Existing perf gates:** the `perf-guardrails` skill, `tests/e2e/test_perf_budgets.py` (server time, query counts
  per request and LCP, measured against `.agents/perf/budgets.json`), and `scripts/perf_triage.py`. That script
  already fuses the Semgrep N+1 findings with the last run.
- **Semgrep:** `.semgrep/rules/performance.yml` already exists. Start from it.
- **Existing query counting:** several tests already hook `before_cursor_execute` (for example
  `tests/dag_traversal_helpers.py` and the costing and planning tests). Consolidate onto the central profiler
  rather than adding another listener.
- **be-cache (MR !779, not merged yet, changes requested):** section 4 says to separate cache hits from database
  work. Read the cache state from `app/core/cache/` once !779 lands. Until then, record the cache as "absent".
  Don't edit be-cache files.
- **Pulse (!778) and Hub (!777):** profile Hub pages only if !777 has merged by the time of the sweep. Don't edit
  either feature.
- **Earlier backlog:** `.agents/reports/perf/2026-11-backlog.md` (from !779) has the measured hotspots, for example
  the 5 MB `/api/core/inventory`. Use it as the first set of expected findings, and as a sanity check that the
  sweep finds them.
- **Safety:** use only private test DBs (`PYTEST_XDIST_WORKER=<x>`). Never point profiling or
  `EXPLAIN ANALYZE` at production. Never store SQL parameters.

---

## Founder brief (verbatim)

Biz-e — SQL Performance Profiling & Regression Detection

### Objective

Review and, where beneficial, extend Biz-e's existing performance instrumentation to provide centralised SQL profiling, endpoint-level query metrics, automated regression detection and N+1 query identification.

The goal is to establish a repeatable, low-overhead mechanism for identifying database performance bottlenecks across the application and preventing regressions as new features are developed.

Prefer extending existing implementations over introducing new infrastructure. If an existing implementation is already superior or adequately covers a requirement, retain it.

### 1. Initial Architecture Review

Before implementing anything:

- Inspect existing SQLAlchemy instrumentation, request tracing, benchmarking, observability and performance testing.
- Review the existing local metrics database, its schema, retention policies and current usage.
- Identify existing query profiling, slow-query detection, N+1 detection and regression analysis capabilities.
- Review existing Semgrep rules and static analysis infrastructure.
- Assess whether existing solutions can be extended rather than duplicated.

Document any gaps and proposed changes before implementation.

Avoid replacing working systems purely to align with this brief.

### 2. Centralised SQL Profiling

Implement or extend centrally configured SQLAlchemy instrumentation capable of capturing SQL operations without modifying individual endpoints.

Collect:

- Flask endpoint, HTTP method and request identifier.
- SQL query count per request.
- Individual SQL execution durations.
- Cumulative SQL execution time per request.
- Normalised query fingerprints.
- Query execution frequency and total cumulative cost.
- Connection pool acquisition wait time, where practical.
- HTTP request duration for correlation.

Support configurable profiling through environment or application configuration.

Ensure thread-safe request correlation, including Gunicorn "gthread" workers and any relevant asynchronous execution paths.

Avoid storing SQL parameters, authentication credentials or sensitive tenant information.

Profiling must impose negligible overhead when disabled.

### 3. Local Metrics Database Integration

Use the existing local metrics database as the primary persistence and comparison mechanism.

Review its existing schema and extend it only where necessary.

Store profiling results with sufficient context to compare:

- Endpoint performance across benchmark runs.
- Query counts and SQL latency distributions.
- Individual query fingerprint performance.
- Baseline versus current implementation.
- Application version or Git commit.
- Dataset size, workload, concurrency and relevant configuration.
- Cache state and database transport configuration (TCP versus Unix sockets).

Record p50, p90, p95 and p99 latency distributions where statistically meaningful.

Retain enough information to identify historical performance regressions without unnecessarily storing every individual SQL execution indefinitely.

Reuse existing metrics storage, reporting and comparison utilities wherever possible.

### 4. Automated Profiling and Benchmark Execution

Integrate profiling with the existing test and benchmarking infrastructure.

The profiling sweep must cover all existing benchmarked workflows, all core application pages and the DAG execution engine.

Do not limit coverage to a small set of representative API endpoints.

#### Required coverage

**Existing workflows**

- Discover and reuse all workflows already implemented in the current test and benchmark suites.
- Preserve existing scenarios, datasets and performance measurements.
- Extend profiling to those workflows without unnecessarily rebuilding their test infrastructure.

**Core application pages**

- Dashboard and Home.
- Inventory management and inventory detail.
- Processes and workflow configuration.
- Batch creation, execution and history.
- Traceability and reconciliation.
- Compliance pages and relevant compliance operations.
- CRM, customers and sales analytics.
- Reporting, settings and other core application pages.
- Any additional core pages discovered during repository inspection.

Include the backend requests required to render each page, not just the initial HTML response.

**DAG engine**

Profile the DAG engine's database interactions across its core operations, including:

- Workflow graph loading and traversal.
- Dependency resolution.
- Batch creation and execution.
- Inventory consumption and output generation.
- Traceability relationships.
- Readiness, expiry and validation checks.
- Reconciliation and downstream state changes.
- Relevant event processing and persistence.

Measure query counts, cumulative SQL time and execution latency across complete DAG operations, including work performed outside HTTP request handlers.

Test DAG workloads with increasing graph complexity, batch counts, inventory records and dependency depth to identify scaling problems.

**Coverage verification**

Generate a coverage inventory showing:

- All discovered core pages and DAG operations.
- Existing workflows reused.
- Endpoints and operations successfully profiled.
- Missing or untested paths.
- Reasons for any exclusions.

The objective is comprehensive coverage of existing workflows, all core pages and the DAG engine, not merely a representative sample.

Support seeded datasets of varying sizes and clearly distinguish cache hits from database-backed execution.

### 5. Automated N+1 and Slow Query Detection

Identify potential inefficiencies, including:

- Repeated SQL fingerprints within a request or DAG operation.
- Query counts increasing with returned record counts or graph complexity.
- Excessive cumulative SQL execution time.
- Individual slow queries.
- Unnecessary repeated database lookups.
- Significant query-count or latency regressions.

Use configurable thresholds and avoid treating every repeated query as a confirmed N+1 defect.

Where appropriate, integrate PostgreSQL "pg_stat_statements" for database-level aggregate statistics.

Use "EXPLAIN (ANALYZE, BUFFERS)" selectively during investigation, with safeguards against executing mutating statements or expensive workloads unintentionally.

### 6. Performance Regression Detection

Use historical results in the local metrics database to compare new benchmark runs against established baselines.

Report:

- Endpoint and DAG operation query-count changes.
- SQL latency changes.
- HTTP and operation latency changes.
- CPU cost changes where available.
- New or worsening N+1 candidates.
- Regressions associated with specific Git commits.

Rank findings by expected performance impact, considering total query cost, execution frequency and affected workflows.

Initially use advisory reporting rather than hard CI failures.

Allow future enforcement of stable query-count budgets and significant, reproducible regressions.

Integrate with existing GitLab MR checks and agent verification workflows where appropriate, without duplicating existing gates.

### 7. Semgrep Rules

Review the existing Semgrep configuration and determine whether additional static analysis can catch common SQLAlchemy performance anti-patterns.

Investigate rules for:

- Database queries executed inside loops.
- Repeated ORM lookups within iterations.
- Potential lazy-loading and N+1 patterns.
- Unbounded ".all()" calls or equivalent materialisation of large result sets.
- Inefficient ORM relationship access patterns.
- Other demonstrable SQLAlchemy anti-patterns found during profiling.

Prefer adapting existing rules where suitable.

Add new rules only when they provide useful signal with acceptable false-positive rates.

Include positive and negative Semgrep rule tests.

Recognise that static analysis cannot reliably detect every N+1 query or runtime performance issue. Semgrep should complement runtime profiling, not replace it.

### 8. Reporting and Developer Experience

Produce a concise, actionable performance report showing:

- Highest-cost endpoints and DAG operations.
- Highest-cost query fingerprints.
- Query counts per endpoint or operation.
- SQL, HTTP and DAG operation latency distributions.
- Suspected N+1 patterns.
- Changes against historical baselines.
- Relevant Git commits and benchmark configurations.
- Coverage gaps and suggested investigation priorities.

Prefer existing reporting interfaces and metrics tooling.

Support a simple command to execute a complete profiling sweep and generate or inspect the results.

Avoid introducing a separate dashboard unless the existing tooling cannot adequately present the information.

### 9. Engineering Requirements

- Reuse existing architecture and dependencies wherever possible.
- Maintain strict tenant isolation and avoid exposing sensitive data.
- Ensure instrumentation is thread-safe and supports non-request DAG execution contexts.
- Handle database failures and profiling errors without affecting application functionality.
- Minimise profiler overhead, especially when disabled.
- Avoid introducing unnecessary production dependencies.
- Ensure benchmark comparisons use equivalent datasets, configurations and workloads.
- Keep metrics retention and storage growth controlled.
- Add deterministic tests for instrumentation, aggregation and regression detection.

### 10. Deliverables

1. Architecture assessment: Existing capabilities, gaps and rationale for changes.
2. Implementation: Extensions to existing profiling, metrics and benchmark infrastructure where justified.
3. Metrics integration: Persisted SQL profiling results and historical comparisons using the local metrics database.
4. Comprehensive coverage: Existing workflows, all core application pages and DAG engine operations.
5. Automated analysis: Slow-query, query-count and N+1 candidate detection.
6. Semgrep improvements: Relevant new or updated rules with tests, where beneficial.
7. Reporting: Ranked endpoint and DAG performance findings with baseline comparisons.
8. Documentation: Configuration, execution commands, coverage inventory, interpretation and limitations.

### Acceptance Criteria

The implementation should allow a developer or agent to execute a single profiling workflow that:

- Runs all existing benchmarked workflows.
- Exercises every discovered core application page and its supporting backend requests.
- Profiles core DAG engine operations, including non-HTTP execution paths.
- Captures SQL metrics across all exercised operations.
- Stores results in the existing local metrics database.
- Compares results with relevant historical baselines.
- Identifies expensive endpoints, DAG operations and suspicious query patterns.
- Highlights meaningful performance regressions.
- Produces an actionable report with an explicit coverage inventory.
- Executes relevant Semgrep checks.
- Does not materially affect normal application performance when profiling is disabled.

Final instruction: Assess the current implementation before making changes. Extend and consolidate existing capabilities where appropriate. If an existing approach is demonstrably better than the proposed design, retain it and document why. Prioritise correctness, maintainability, comprehensive coverage, low overhead and actionable performance insights over unnecessary architectural complexity.
