# Spec: central SQL profiler (PERF-SQLPROF-CORE)

Status: built 2026-11-30 (sqlprof-core). Design: section 3a of the assessment
(`.agents/reports/perf/sql-profiling-assessment.md`, MR !781) and sections 2, 3 and 9 of the founder brief
(`.agents/plans/sql-profiling.md`). Later slices: SWEEP (coverage harness), DETECT (analysis and report),
SEMGREP. They are out of scope here.

## What it is

`app/observability/sql_profile.py` counts and times every SQL statement the app runs, and attributes it to
the request or operation that ran it, with no change to any endpoint. It is off in production. It is `counts` in
`local.ini` and `test.ini` (founder decision 2026-11-30: on in local and test). Tests and scripts can raise it to `full`
for themselves.

| Mode | Cost | What it records |
|---|---|---|
| `off` | nothing: **no listener is attached** | nothing |
| `counts` | two Python callbacks per statement | per scope: statements, SQL ms, errors |
| `full` | `counts`, plus one memoised normalisation per distinct statement string, plus a pool-wait timer | per scope and fingerprint: calls, max per scope, total, p50, p95 and max ms; pool acquisition wait |

Config: `[observability] sql_profile = off|counts|full`. `$BIZE_SQL_PROFILE` overrides it. An unknown value
means `off`, with a warning.

## Decisions

- **D1. Signals, not `before_request`.** A request scope opens on Flask's `request_started` and closes on
  `request_tearing_down`. That way it covers the tenant middleware's own queries. It also means a test can
  turn the profiler on for an app that has already served requests, where Flask would refuse a new
  `before_request`.
- **D2. Scopes live in a `ContextVar`, and the scope records the thread that opened it.** A statement from
  any other thread goes to `unscoped`, even when that thread inherited the context (as free-threaded Python
  builds do). Under gthread, every request runs on its own thread, so this rule rules out cross-attribution
  outright. Per-statement updates touch only the scope object. The process aggregate takes one lock per
  scope close, never one per statement.
- **D3. `@traced` opens an operation scope named after the span**: kind `dag` for `dag.*`, otherwise `op`.
  It passes the name only, because span attributes carry org and record ids.
- **D4. Statements go to the innermost scope.** Closing a scope adds its totals into its parent, so a
  request's `count` includes the `dag.traverse` it called. Per-fingerprint rows belong to the innermost
  scope only.
- **D5. Pool wait (`full` only)** wraps `engine.pool._do_get` with a timer, as an instance attribute. Uninstall
  deletes that attribute again. `QueuePool._do_get` is private; a test pins it. If it is missing, the
  profiler logs once and degrades to the `checkout` gauge (`pool_checked_out_max`).
- **D6. The app never connects to `bize_dev`.** `snapshot()` returns the aggregate. `test_perf_budgets` hands
  it to `metrics_db.record_perf(..., sql_profile=)`, and later sweep scripts call
  `metrics_db.record_sql_profile(snapshot, suite=..., dataset=..., ...)`.
- **D7. Deviations from the 3a draft.** Each is in the MR description:
  - `op_p{50,90,95,99}_ms` metrics for non-HTTP operations, so DAG latency is not stored under `http_*`.
  - `sql_p{50,90}_ms` and `sql_p99_ms`, alongside the draft's `sql_p95_ms`.
  - `perf_baseline` is filtered to `suite = 'perf_budgets'`. Without this, a sweep run on main would push
    budget runs out of the last-20 window. Every existing row is `perf_budgets` by default, so the view's
    output does not change.
  - Fingerprints are never pruned. They are tiny, and keeping them means a prune cannot race a writer that
    references one.
  - `metrics_db.py check` still requires only the original 7 tables. The live `bize_dev` is migrated by
    hand, and until then the `data_stores` job must not go red.

## Acceptance criteria → tests

| # | Criterion | Test |
|---|---|---|
| AC1 | `off` attaches no listener (`engine.dispatch` unchanged, signals not connected); `create_app()` with `off` leaves the app engine bare; env overrides ini; prod ini files are `off`, local and test are `counts` | `tests/test_sql_profile.py::test_off_attaches_no_listener_to_the_engine`, `test_create_app_with_profile_off_leaves_the_app_engine_bare`, `test_env_var_overrides_ini_and_unknown_is_off`, `test_ini_files_set_the_agreed_modes` |
| AC2 | Request scopes use the endpoint and the request id; operations and `@traced` get scopes; nested scopes roll up; unscoped statements are counted; a reused thread starts clean; concurrent threads never cross-attribute | `test_request_scope_names_the_endpoint_and_feeds_the_access_log`, `test_operation_counts_and_times_its_statements`, `test_traced_functions_get_a_profiling_scope`, `test_nested_scopes_attribute_to_innermost_and_roll_up`, `test_statements_outside_any_scope_are_counted_unscoped`, `test_requests_on_a_reused_thread_start_clean`, `test_concurrent_threads_never_cross_attribute`, `test_scope_from_another_thread_is_never_borrowed` |
| AC3 | Handlers never read parameters; a fault in any handler never fails a statement or a request; failed statements are counted; `hide_parameters` stays on | `test_handlers_never_read_parameters`, `test_a_profiler_fault_never_fails_the_statement`, `test_failed_statements_are_counted_as_errors` (`test_install_keeps_hide_parameters` is a pin only: `install()` never touches the flag) |
| AC4 | A single-pass scanner strips quoted strings (email, `''` escapes, E-strings, dollar quotes with any tag, nested block comments, unterminated strings) and PG16 number forms (`1_000`, `0b1`, `0o7`, `0x_F`), UUIDs, every number form, comments, and `IN`, `ARRAY` and `VALUES` lists; the fingerprint is 16 hex characters and blind to literals | `test_normalize_strips_every_literal`, `test_normalize_collapses_lists_and_placeholders_to_one_shape`, `test_fingerprint_is_16_hex_and_literal_blind`, `test_snapshot_never_holds_an_inlined_literal` |
| AC5 | Pool wait is measured in `full` mode, is not wrapped in `counts` mode, and degrades without `_do_get` | `test_full_mode_measures_pool_wait`, `test_counts_mode_does_not_wrap_the_pool`, `test_pool_without_do_get_degrades_to_the_gauge`, `test_queuepool_still_has_the_private_do_get_we_wrap`, `test_pool_wait_survives_engine_dispose` (the wrapper follows `engine.dispose()` to the new pool) |
| AC6 | The access log carries `sql_count` and `sql_ms` only when the profiler is on; the aggregate is written with the perf run, and a DB not yet migrated still records perf results | `test_access_log_has_no_sql_fields_when_off`, `tests/test_metrics_db_sql_profile.py::test_record_perf_attaches_the_profile_to_the_same_run`, `test_record_perf_still_records_on_a_database_not_yet_migrated`, `test_record_sql_profile_stores_the_run_context`, `test_a_live_profile_round_trips_without_any_literal` |
| AC7 | The schema change is additive and idempotent, and old rows stay valid; `perf_baseline` output is unchanged; the widened CHECKs still reject junk; `bize_dev_rw` can append but not delete; prune applies 180 days to main runs and 30 to others, dry-run deletes nothing, and runs and results are kept | `test_upgrade_keeps_old_rows_valid_and_the_baseline_unchanged`, `test_widened_checks_accept_new_values_and_still_reject_junk`, `test_rw_role_can_append_profiles_but_not_delete`, `test_prune_dry_run_counts_and_deletes_nothing`, `test_prune_deletes_only_expired_profile_rows`, `test_check_does_not_require_the_new_tables_yet` |
| AC8 | `instrument_performance` reads its counts from the collector through the same `REGISTRY` API, and nesting it does not double-count; query counts match the old listener route by route; a request's count includes the `@traced` calls inside it | `test_request_count_includes_traced_calls_inside_it`, `tests/e2e/test_perf_budgets.py` (run in `mr_perf`); the before/after comparison is in the MR |
| AC9 | Overhead is measured in all three modes on a realistic endpoint | `scripts/sql_profile_overhead.py`; the numbers are in the MR |

## Tenant safety

Statement text is normalised before it is stored, so no literal survives (AC4). Parameters are never read
(AC3). Scope names are endpoint and operation names. Labels stay in memory, and the caller must not put
tenant data in them. `dataset_rows` holds counts only. The access log fields are two numbers.

## Follow-ups (not in this MR)

- Move the 21 ad-hoc `before_cursor_execute` listeners in `tests/` and `tests/dag_traversal_helpers.py::QueryCounter`
  onto `tests/sql_profile_helpers.py::count_queries()`. The assertions stay exactly as strong.
- `metrics_db.latest_perf_run()` should filter by `suite` once SWEEP writes non-budget runs. → fixed by findings-sweep 2026-12-19.
- SWEEP, DETECT and SEMGREP, as in the assessment, sections 3b to 3d.
- Founder call R3: whether production ever runs `counts`. It is `off` until the founder decides.
