-- Biz-E development metrics store (database `bize_dev`, schema `metrics`).
--
-- Replaces the append-only repo files that conflicted on every MR:
--   .agents/metrics/runs.jsonl, .agents/metrics/outcomes.jsonl  -> skill_runs, skill_outcomes
--   .agents/reports/perf/last-run.json                          -> perf_runs, perf_results
--
-- Idempotent: scripts/metrics_db.py migrate re-applies it safely. Rows are append-only;
-- the CI/agent role gets INSERT + SELECT only, so a runaway job cannot rewrite history.

CREATE SCHEMA IF NOT EXISTS metrics;
SET search_path = metrics;

-- One row per skill run (who ran, what they found, verdict). Joins to skill_outcomes on ref.
CREATE TABLE IF NOT EXISTS skill_runs (
    id          bigserial PRIMARY KEY,
    ts          timestamptz NOT NULL DEFAULT now(),
    skill       text NOT NULL CHECK (skill <> ''),
    run_type    text NOT NULL CHECK (run_type IN ('chained', 'scheduled', 'interactive')),
    scope       text,
    findings    integer NOT NULL DEFAULT 0 CHECK (findings >= 0),
    verdict     text NOT NULL CHECK (verdict IN
                    ('clean', 'patched', 'findings-open', 'could-not-reproduce', 'error', 'skipped')),
    ref         text,               -- MR ref (!123) or branch name: the join key
    duration_s  double precision,
    notes       text,
    commit_sha  text,
    mr_iid      integer,
    pipeline_id bigint
);
-- Makes legacy imports and spool flushes idempotent (same instant + skill + ref == same run).
CREATE UNIQUE INDEX IF NOT EXISTS skill_runs_identity
    ON skill_runs (ts, skill, (coalesce(ref, '')));
CREATE INDEX IF NOT EXISTS skill_runs_ref ON skill_runs (ref);

-- One row per resolved run/MR. The latest row per ref wins (an MR closed, reopened and
-- merged scores as merged), so ordering is (ts, id).
CREATE TABLE IF NOT EXISTS skill_outcomes (
    id      bigserial PRIMARY KEY,
    ts      timestamptz NOT NULL DEFAULT now(),
    ref     text NOT NULL CHECK (ref <> ''),
    outcome text NOT NULL CHECK (outcome IN ('merged', 'closed', 'amended', 'escaped', 'superseded')),
    skill   text,
    notes   text
);
CREATE UNIQUE INDEX IF NOT EXISTS skill_outcomes_identity
    ON skill_outcomes (ts, ref, outcome, (coalesce(skill, '')));
CREATE INDEX IF NOT EXISTS skill_outcomes_ref ON skill_outcomes (ref, ts, id);

-- One row per perf test run, keyed to the commit / MR / pipeline that produced it.
CREATE TABLE IF NOT EXISTS perf_runs (
    id          bigserial PRIMARY KEY,
    measured_at timestamptz NOT NULL DEFAULT now(),
    commit_sha  text NOT NULL,
    branch      text,
    is_main     boolean NOT NULL DEFAULT false,   -- baselines are built only from these
    mr_iid      integer,
    pipeline_id bigint,
    job_id      bigint,
    source      text NOT NULL DEFAULT 'local' CHECK (source IN ('local', 'ci'))
);
CREATE INDEX IF NOT EXISTS perf_runs_main ON perf_runs (measured_at DESC) WHERE is_main;
CREATE INDEX IF NOT EXISTS perf_runs_commit ON perf_runs (commit_sha);

-- One row per (run, route, metric). `queries` is deterministic and gates; timings are noisy.
CREATE TABLE IF NOT EXISTS perf_results (
    run_id       bigint NOT NULL REFERENCES perf_runs (id) ON DELETE CASCADE,
    route        text NOT NULL,
    kind         text NOT NULL,     -- CHECK below, widened by PERF-SQLPROF-CORE
    metric       text NOT NULL,     -- CHECK below, widened by PERF-SQLPROF-CORE
    value        double precision NOT NULL,
    over_budget  boolean NOT NULL DEFAULT false,
    over_ceiling boolean NOT NULL DEFAULT false,
    PRIMARY KEY (run_id, route, metric)
);
CREATE INDEX IF NOT EXISTS perf_results_lookup ON perf_results (route, metric, run_id DESC);

-- PERF-SQLPROF-CORE (assessment 3a): run context, so runs are compared only with equivalent runs.
-- Additive only: every column has a default that describes the rows written before it existed
-- (the perf_budgets E2E suite on the empty fixture org, one client, no app cache, TCP).
ALTER TABLE perf_runs
    ADD COLUMN IF NOT EXISTS suite        text NOT NULL DEFAULT 'perf_budgets',  -- perf_budgets | sweep | dag_scale | load
    ADD COLUMN IF NOT EXISTS dataset      text NOT NULL DEFAULT 'fixture',       -- fixture | synthetic-1x | synthetic-10x ...
    ADD COLUMN IF NOT EXISTS dataset_rows jsonb,                                 -- {"inventory_items": 4670}: counts only
    ADD COLUMN IF NOT EXISTS concurrency  integer NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS cache_state  text NOT NULL DEFAULT 'absent',
    ADD COLUMN IF NOT EXISTS db_transport text NOT NULL DEFAULT 'tcp',
    ADD COLUMN IF NOT EXISTS config       jsonb;                                 -- pool sizes, profile mode, PG version
-- Named CHECKs, dropped and re-added so a re-run of this file converges on the current definition.
ALTER TABLE perf_runs
    DROP CONSTRAINT IF EXISTS perf_runs_suite_check,
    ADD CONSTRAINT perf_runs_suite_check CHECK (suite <> ''),
    DROP CONSTRAINT IF EXISTS perf_runs_dataset_check,
    ADD CONSTRAINT perf_runs_dataset_check CHECK (dataset <> ''),
    DROP CONSTRAINT IF EXISTS perf_runs_concurrency_check,
    ADD CONSTRAINT perf_runs_concurrency_check CHECK (concurrency >= 1),
    DROP CONSTRAINT IF EXISTS perf_runs_cache_state_check,
    ADD CONSTRAINT perf_runs_cache_state_check CHECK (cache_state IN ('absent', 'off', 'cold', 'warm', 'mixed')),
    DROP CONSTRAINT IF EXISTS perf_runs_db_transport_check,
    ADD CONSTRAINT perf_runs_db_transport_check CHECK (db_transport IN ('tcp', 'unix')),
    DROP CONSTRAINT IF EXISTS perf_runs_dataset_rows_check,
    ADD CONSTRAINT perf_runs_dataset_rows_check CHECK (dataset_rows IS NULL OR jsonb_typeof(dataset_rows) = 'object'),
    DROP CONSTRAINT IF EXISTS perf_runs_config_check,
    ADD CONSTRAINT perf_runs_config_check CHECK (config IS NULL OR jsonb_typeof(config) = 'object');
CREATE INDEX IF NOT EXISTS perf_runs_suite ON perf_runs (suite, dataset, measured_at DESC);

-- New kinds (DAG and other non-HTTP operations) and metrics. Widening only: every old row stays valid.
ALTER TABLE perf_results
    DROP CONSTRAINT IF EXISTS perf_results_kind_check,
    ADD CONSTRAINT perf_results_kind_check CHECK (kind IN ('api', 'page', 'dag', 'op')),
    DROP CONSTRAINT IF EXISTS perf_results_metric_check,
    ADD CONSTRAINT perf_results_metric_check CHECK (metric IN (
        'backend_ms', 'queries', 'lcp_ms',
        'sql_ms', 'http_p50_ms', 'http_p90_ms', 'http_p95_ms', 'http_p99_ms',
        'op_p50_ms', 'op_p90_ms', 'op_p95_ms', 'op_p99_ms',     -- non-HTTP operation wall time
        'sql_p50_ms', 'sql_p90_ms', 'sql_p95_ms', 'sql_p99_ms',
        'cpu_ms', 'bytes', 'pool_wait_ms', 'repeat_max'));

-- Rolling baseline: median of the last 20 main-branch runs per route + metric. A single
-- stored number would flap on a noisy runner; the median over recent main does not, and an
-- MR can never move its own goalposts because only is_main runs feed it. Only the
-- perf_budgets suite feeds it (every row before PERF-SQLPROF-CORE is that suite), so a sweep
-- or DAG-scale run on main can never push perf_budgets runs out of the last 20.
CREATE OR REPLACE VIEW perf_baseline AS
WITH recent AS (
    SELECT id FROM perf_runs WHERE is_main AND suite = 'perf_budgets'
    ORDER BY measured_at DESC, id DESC LIMIT 20
)
SELECT r.route,
       r.metric,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY r.value) AS median,
       count(*)                                              AS samples
FROM perf_results r
JOIN recent ON recent.id = r.run_id
GROUP BY r.route, r.metric;

-- Browser audit samples are separate from the rolling CI performance baseline.
CREATE TABLE IF NOT EXISTS page_load_runs (
    id          bigserial PRIMARY KEY,
    recorded_at timestamptz NOT NULL DEFAULT now(),
    commit_sha  text NOT NULL,
    branch      text,
    mr_iid      integer,
    pipeline_id bigint,
    job_id      bigint,
    source      text NOT NULL CHECK (source IN ('local', 'ci')),
    label       text
);

CREATE TABLE IF NOT EXISTS page_load_samples (
    run_id       bigint NOT NULL REFERENCES page_load_runs (id) ON DELETE CASCADE,
    route        text NOT NULL,
    cache        text NOT NULL CHECK (cache IN ('cold', 'warm')),
    sample       integer NOT NULL CHECK (sample >= 0),
    metrics      jsonb NOT NULL CHECK (jsonb_typeof(metrics) = 'object'),
    PRIMARY KEY (run_id, route, cache, sample)
);

-- Dated market observations from the market-research skill. A report may contain both
-- point measurements and estimate ranges; source/method fields keep comparisons auditable.
CREATE TABLE IF NOT EXISTS market_indicators (
    id                 bigserial PRIMARY KEY,
    scope_key          text NOT NULL CHECK (scope_key <> ''),
    report_path        text NOT NULL CHECK (report_path <> ''),
    metric_key         text NOT NULL CHECK (metric_key <> ''),
    measured_on        date NOT NULL,
    period_start       date,
    period_end         date,
    value              numeric,
    lower_bound        numeric,
    upper_bound        numeric,
    unit               text NOT NULL CHECK (unit <> ''),
    geography          text NOT NULL CHECK (geography <> ''),
    segment            text,
    source_ref         text NOT NULL CHECK (source_ref <> ''),
    source_published_on date,
    confidence         text NOT NULL CHECK (confidence IN ('low', 'medium', 'high')),
    method             text,
    refresh_cadence    text,
    threshold_operator text CHECK (threshold_operator IN ('above', 'below')),
    threshold_value    numeric,
    captured_at        timestamptz NOT NULL DEFAULT now(),
    CHECK (value IS NOT NULL OR lower_bound IS NOT NULL OR upper_bound IS NOT NULL),
    CHECK (lower_bound IS NULL OR upper_bound IS NULL OR lower_bound <= upper_bound),
    CHECK (value IS NULL OR lower_bound IS NULL OR value >= lower_bound),
    CHECK (value IS NULL OR upper_bound IS NULL OR value <= upper_bound),
    CHECK ((threshold_operator IS NULL) = (threshold_value IS NULL)),
    CHECK (period_start IS NULL OR period_end IS NULL OR period_start <= period_end)
);
CREATE UNIQUE INDEX IF NOT EXISTS market_indicators_identity
    ON market_indicators (report_path, metric_key);
CREATE INDEX IF NOT EXISTS market_indicators_history
    ON market_indicators (scope_key, metric_key, measured_on DESC);

-- PERF-SQLPROF-CORE: SQL profile aggregates from app/observability/sql_profile.py, written by tests and
-- scripts (never by the app). One row per normalised statement shape: literals stripped, no parameters.
CREATE TABLE IF NOT EXISTS sql_fingerprints (
    fingerprint text PRIMARY KEY CHECK (fingerprint ~ '^[0-9a-f]{16}$'),  -- 16-hex sha1 of `normalized`
    normalized  text NOT NULL CHECK (normalized <> ''),
    first_seen  timestamptz NOT NULL DEFAULT now()
);

-- Aggregated per run x scope x fingerprint, never per execution. Pruned by `metrics_db.py prune`
-- (main runs 180 days, others 30); perf_runs / perf_results are kept.
CREATE TABLE IF NOT EXISTS sql_profile (
    run_id        bigint  NOT NULL REFERENCES perf_runs (id) ON DELETE CASCADE,
    scope         text    NOT NULL CHECK (scope <> ''),  -- endpoint ('core.inventory_list') or op ('dag.traverse')
    kind          text    NOT NULL CHECK (kind IN ('api', 'page', 'dag', 'op')),
    fingerprint   text    NOT NULL REFERENCES sql_fingerprints (fingerprint),
    scopes_seen   integer NOT NULL CHECK (scopes_seen >= 0),  -- requests/ops of this scope that ran it
    calls         integer NOT NULL CHECK (calls >= 0),
    max_per_scope integer NOT NULL CHECK (max_per_scope >= 0),  -- the N+1 signal
    total_ms      double precision NOT NULL CHECK (total_ms >= 0),
    p50_ms        double precision,
    p95_ms        double precision,
    max_ms        double precision,
    PRIMARY KEY (run_id, scope, fingerprint)
);
CREATE INDEX IF NOT EXISTS sql_profile_fp ON sql_profile (fingerprint, run_id DESC);
