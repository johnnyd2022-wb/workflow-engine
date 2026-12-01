# Spec: SQL detection and the ranked report (PERF-SQLPROF-DETECT)

status: approved-unattended (orchestrator brief `sqlprof-detect-20261201`, design = assessment section 3c)
brief: `.agents/plans/sql-profiling.md` sections 5, 6, 8 · assessment `.agents/reports/perf/sql-profiling-assessment.md` 3c

## What it adds

| Piece | Where | Gates? |
|---|---|---|
| Partitioned baseline: last 20 main runs, median, of one (suite, dataset, cache_state) | `scripts/metrics_db.py` `perf_baseline()` | The `mr_perf` gate reads it with the perf test's own partition. The semantics are unchanged: same window, median, 25% / +2, MRs only. |
| Advisory signals: repeat, scaling, slow, SQL share, per-scope and per-fingerprint regression with commits | `scripts/sql_detect.py` | No. Every finding is a *candidate*. |
| Thresholds | `.agents/perf/budgets.json` → `detect` | — |
| Report sections | `scripts/perf_triage.py --sql [--markdown \| --write-report \| --json]` | No. `--check` ignores SQL findings. |
| `pg_stat_statements`, diffed by `queryid` | `scripts/sql_pgss.py`. Locally `workflow perf sweep --pgss` runs it on a throwaway `postgres:16`. In CI, only the `mr_perf` / `perf_baseline` service is changed, with artifact `perf-pgss.json`. | No. |
| Guarded `EXPLAIN (ANALYZE, BUFFERS)` | `scripts/sql_explain.py`, a developer tool | It refuses: CI, non-local runs, non-SELECT statements, locking, writing CTEs, side-effect functions, truncated text, any DB other than the sweep's marked `_<worker>` copy, and any parameter not sampled from that DB's seed. |
| Ratchet recalibration | `budgets.json` overrides `_why`, the defaults `page._why`, `test_perf_budgets_config.py` | — |

## Decisions and assumptions

- **No bize_dev schema change.** The `perf_baseline` view is unchanged. The partition lives in the query in
  `metrics_db.perf_baseline()`. Checked on 2026-12-01: for the default partition it returns the same 66
  (route, metric) rows as the view, value for value. `pg_stat_statements` diffs are not stored in bize_dev,
  because there is no table for them. They live in the sweep's raw results and its report, and in CI's
  `perf-pgss.json` artifact.
- **"Main baseline" for sweeps:** sweeps are local runs, so `is_main` is false for all of them. A sweep run
  joins the baseline when its commit is on `origin/main` (`git merge-base --is-ancestor`), or when it is a CI
  main run. A head is never in its own baseline, and only older runs count.
- **N+1 grouping:** fingerprints in one scope whose repeat counts are within 5% of each other form one loop body.
  That gives *k per item × n items*: sales reconcile 3 × 1000, FIFO 9 × 500, stock-value 2 × 183.
- **Frequency** in "SQL time × frequency" is `scopes_seen` in `sweep-pages`, meaning how often one walk through
  every page fired the scope. The `sweep-api` replay counts as frequency 1, because its 5× replay is not
  traffic. DAG operations count once per run at each size.
- **DAG findings use only the newest `dag_scale` run.** The DAG module builds its own orgs, so the dataset
  doesn't change those numbers.
- **The CI perf jobs override `services` and `variables`** (YAML anchor `.perf_pgss_service`). Every other job
  keeps `mr_e2e`'s service.
- **`BIZE_PRIVATE_DB_HOST` / `_PORT`** is a `config_loader` override. It applies only in local/test and only
  when `PYTEST_XDIST_WORKER` is set. It lets the sweep's children reach the throwaway server.

## Limitations

- Timings come from one laptop with no network between app and DB. They are reported, never gated.
- A p95 is stored only with 20 or more samples. Below that the report shows the max and says so.
- Coverage gaps cover only GET `/api` endpoints that no page fired. Pages are listed in `sql-sweep-<date>.md`.
- `sql_explain.py` binds `LIMIT ?` / `OFFSET ?` to 100 / 0, and every other `?` to a value sampled from the
  seed org. It can't recover the exact value a request used, by design.
