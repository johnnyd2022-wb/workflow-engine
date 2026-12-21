"""PERF-SQLPROF-CORE: the bize_dev schema extension, the SQL profile writers and `metrics_db.py prune`.

Everything runs against a throwaway database created on the test Postgres server for this module and
dropped after it. Nothing here touches the live bize_dev.
"""

from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import metrics_db  # noqa: E402

psycopg2 = pytest.importorskip("psycopg2")

SCHEMA_SQL = (REPO_ROOT / "metrics_db" / "schema.sql").read_text(encoding="utf-8")
GRANTS_SQL = (REPO_ROOT / "metrics_db" / "grants.sql").read_text(encoding="utf-8")

# The perf tables exactly as metrics_db/schema.sql defined them on main before PERF-SQLPROF-CORE
# (origin/main 64142830). The upgrade test loads rows into this shape, then applies today's file.
PRE_SQLPROF_SCHEMA = """
CREATE SCHEMA IF NOT EXISTS metrics;
SET search_path = metrics;
CREATE TABLE IF NOT EXISTS perf_runs (
    id          bigserial PRIMARY KEY,
    measured_at timestamptz NOT NULL DEFAULT now(),
    commit_sha  text NOT NULL,
    branch      text,
    is_main     boolean NOT NULL DEFAULT false,
    mr_iid      integer,
    pipeline_id bigint,
    job_id      bigint,
    source      text NOT NULL DEFAULT 'local' CHECK (source IN ('local', 'ci'))
);
CREATE TABLE IF NOT EXISTS perf_results (
    run_id       bigint NOT NULL REFERENCES perf_runs (id) ON DELETE CASCADE,
    route        text NOT NULL,
    kind         text NOT NULL CHECK (kind IN ('api', 'page')),
    metric       text NOT NULL CHECK (metric IN ('backend_ms', 'queries', 'lcp_ms')),
    value        double precision NOT NULL,
    over_budget  boolean NOT NULL DEFAULT false,
    over_ceiling boolean NOT NULL DEFAULT false,
    PRIMARY KEY (run_id, route, metric)
);
CREATE OR REPLACE VIEW perf_baseline AS
WITH recent AS (
    SELECT id FROM perf_runs WHERE is_main ORDER BY measured_at DESC, id DESC LIMIT 20
)
SELECT r.route,
       r.metric,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY r.value) AS median,
       count(*)                                              AS samples
FROM perf_results r
JOIN recent ON recent.id = r.run_id
GROUP BY r.route, r.metric;
"""


def _admin_params() -> dict:
    from app.utils.config_loader import config

    return {
        "host": config.db_host,
        "port": config.db_port,
        "user": config.db_user,
        "password": config.db_password,
        "connect_timeout": 5,
    }


@pytest.fixture
def scratch_db():
    """A brand-new database on the test server; yields its connection params, drops it after."""
    name = f"sqlprof_metrics_{uuid.uuid4().hex[:10]}"
    params = _admin_params()
    try:
        admin = psycopg2.connect(dbname="postgres", **params)
    except psycopg2.Error as e:
        pytest.skip(f"test Postgres not reachable: {type(e).__name__}")
    admin.autocommit = True
    try:
        with admin.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{name}"')
    except psycopg2.Error as e:
        admin.close()
        pytest.skip(f"cannot create a scratch database here: {type(e).__name__}")
    try:
        yield {**params, "dbname": name}
    finally:
        with admin.cursor() as cur:
            cur.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.close()


def _apply(params: dict, sql: str) -> None:
    conn = psycopg2.connect(**params)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(sql)
    finally:
        conn.close()


def _query(params: dict, sql: str, args=None) -> list[tuple]:
    conn = psycopg2.connect(options="-c search_path=metrics", **params)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall() if cur.description else []
    finally:
        conn.close()


@pytest.fixture
def metrics_env(scratch_db, monkeypatch):
    """Point scripts/metrics_db.py at the scratch database (the env path CI uses)."""
    monkeypatch.setenv("BIZE_METRICS_HOST", str(scratch_db["host"]))
    monkeypatch.setenv("BIZE_METRICS_PORT", str(scratch_db["port"]))
    monkeypatch.setenv("BIZE_METRICS_DB", scratch_db["dbname"])
    monkeypatch.setenv("BIZE_METRICS_USER", scratch_db["user"])
    monkeypatch.setenv("BIZE_METRICS_PASSWORD", scratch_db["password"] or "unused")
    monkeypatch.delenv("BIZE_METRICS_SCHEMA", raising=False)
    for var in ("GITLAB_CI", "CI_MERGE_REQUEST_IID", "CI_COMMIT_REF_NAME"):
        monkeypatch.delenv(var, raising=False)
    return scratch_db


def _seed_old_runs(params: dict, n: int = 25) -> None:
    rows = []
    for i in range(n):
        rows.append(
            f"INSERT INTO perf_runs (measured_at, commit_sha, branch, is_main, source) "
            f"VALUES (now() - interval '{n - i} hours', 'c{i}', 'main', true, 'ci');"
            f"INSERT INTO perf_results (run_id, route, kind, metric, value) VALUES "
            f"(currval('perf_runs_id_seq'), '/api/core/inventory', 'api', 'queries', {20 + i % 3}),"
            f"(currval('perf_runs_id_seq'), '/core/home', 'page', 'backend_ms', {100 + i});"
        )
    _apply(params, "SET search_path = metrics;" + "".join(rows))


# --------------------------------------------------------------------------------------
# AC7: the schema change is additive, idempotent, and keeps perf_baseline's semantics
# --------------------------------------------------------------------------------------


def test_upgrade_keeps_old_rows_valid_and_the_baseline_unchanged(scratch_db):
    _apply(scratch_db, PRE_SQLPROF_SCHEMA)
    _seed_old_runs(scratch_db)
    baseline_sql = "SELECT route, metric, median, samples FROM perf_baseline ORDER BY route, metric"
    before = _query(scratch_db, baseline_sql)
    results_before = _query(scratch_db, "SELECT * FROM perf_results ORDER BY run_id, route, metric")

    _apply(scratch_db, SCHEMA_SQL)
    _apply(scratch_db, SCHEMA_SQL)  # idempotent: metrics_db.py migrate re-applies it every time

    assert _query(scratch_db, baseline_sql) == before
    assert _query(scratch_db, "SELECT * FROM perf_results ORDER BY run_id, route, metric") == results_before
    contexts = _query(
        scratch_db,
        "SELECT DISTINCT suite, dataset, dataset_rows, concurrency, cache_state, db_transport, config FROM perf_runs",
    )
    assert contexts == [("perf_budgets", "fixture", None, 1, "absent", "tcp", None)]

    # A newer main run from another suite must not push perf_budgets runs out of the baseline window.
    _apply(
        scratch_db,
        "SET search_path = metrics;"
        "INSERT INTO perf_runs (commit_sha, branch, is_main, source, suite) VALUES ('s1', 'main', true, 'ci', 'sweep');"
        "INSERT INTO perf_results (run_id, route, kind, metric, value) VALUES "
        "(currval('perf_runs_id_seq'), '/api/core/inventory', 'api', 'queries', 999),"
        "(currval('perf_runs_id_seq'), 'dag.traverse', 'dag', 'sql_ms', 3.5);",
    )
    assert _query(scratch_db, baseline_sql) == before


def test_widened_checks_accept_new_values_and_still_reject_junk(scratch_db):
    _apply(scratch_db, SCHEMA_SQL)
    _apply(scratch_db, "SET search_path = metrics; INSERT INTO perf_runs (commit_sha) VALUES ('x');")
    for kind, metric in (("dag", "op_p95_ms"), ("op", "pool_wait_ms"), ("api", "repeat_max"), ("page", "http_p99_ms")):
        _apply(
            scratch_db,
            f"SET search_path = metrics; INSERT INTO perf_results (run_id, route, kind, metric, value) "
            f"VALUES (1, '{kind}-{metric}', '{kind}', '{metric}', 1);",
        )
    bad = [
        "INSERT INTO perf_results (run_id, route, kind, metric, value) VALUES (1, 'r', 'cron', 'queries', 1)",
        "INSERT INTO perf_results (run_id, route, kind, metric, value) VALUES (1, 'r', 'api', 'vibes', 1)",
        "INSERT INTO perf_runs (commit_sha, cache_state) VALUES ('x', 'lukewarm')",
        "INSERT INTO perf_runs (commit_sha, db_transport) VALUES ('x', 'carrier-pigeon')",
        "INSERT INTO perf_runs (commit_sha, concurrency) VALUES ('x', 0)",
        "INSERT INTO sql_fingerprints (fingerprint, normalized) VALUES ('not-hex', 'SELECT ?')",
    ]
    for sql in bad:
        with pytest.raises(psycopg2.errors.CheckViolation):
            _apply(scratch_db, f"SET search_path = metrics; {sql};")


def test_rw_role_can_append_profiles_but_not_delete(scratch_db):
    role = f"sqlprof_rw_{uuid.uuid4().hex[:8]}"
    _apply(scratch_db, SCHEMA_SQL)
    try:
        _apply(scratch_db, f"CREATE ROLE {role} LOGIN PASSWORD 'scratch-only'")
    except psycopg2.Error:
        pytest.skip("this test server does not allow CREATE ROLE")
    try:
        _apply(scratch_db, f'GRANT CONNECT ON DATABASE "{scratch_db["dbname"]}" TO {role};')
        _apply(scratch_db, GRANTS_SQL.replace("bize_dev_rw", role))
        _apply(scratch_db, "SET search_path = metrics; INSERT INTO perf_runs (commit_sha) VALUES ('x');")
        as_rw = {**scratch_db, "user": role, "password": "scratch-only"}
        for _ in range(2):  # ON CONFLICT DO NOTHING needs only INSERT
            _query(
                as_rw,
                "INSERT INTO sql_fingerprints (fingerprint, normalized) VALUES ('aaaaaaaaaaaaaaaa', 'SELECT ?') "
                "ON CONFLICT (fingerprint) DO NOTHING",
            )
        _query(
            as_rw,
            "INSERT INTO sql_profile (run_id, scope, kind, fingerprint, scopes_seen, calls, max_per_scope, total_ms) "
            "VALUES (1, 'core.x', 'api', 'aaaaaaaaaaaaaaaa', 1, 1, 1, 0.5)",
        )
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            _query(as_rw, "DELETE FROM sql_profile")
    finally:
        _apply(scratch_db, f"DROP OWNED BY {role}; DROP ROLE {role};")


# --------------------------------------------------------------------------------------
# AC6: writers
# --------------------------------------------------------------------------------------

SNAPSHOT = {
    "mode": "full",
    "scopes": {
        "core.inventory_list": {
            "kind": "api",
            "scopes_seen": 3,
            "calls": 30,
            "max_per_scope": 10,
            "sql_ms": 12.0,
            "errors": 0,
            "pool_wait_ms": 0.3,
            "durations_ms": [20.0, 25.0, 30.0],
            "sql_durations_ms": [3.0, 4.0, 5.0],
            "fingerprints": {
                "aaaaaaaaaaaaaaaa": {
                    "calls": 24,
                    "scopes": 3,
                    "max_per_scope": 8,
                    "total_ms": 9.0,
                    "durations_ms": [0.3] * 24,
                },
                "bbbbbbbbbbbbbbbb": {
                    "calls": 6,
                    "scopes": 3,
                    "max_per_scope": 2,
                    "total_ms": 3.0,
                    "durations_ms": [0.5] * 6,
                },
                "1111111111111111": {
                    "calls": 1,
                    "scopes": 1,
                    "max_per_scope": 1,
                    "total_ms": 0.1,
                    "durations_ms": [0.1],
                },
            },
        },
        "dag.traverse": {
            "kind": "dag",
            "scopes_seen": 1,
            "calls": 2,
            "max_per_scope": 2,
            "sql_ms": 1.0,
            "errors": 0,
            "pool_wait_ms": 0.0,
            "durations_ms": [4.0],
            "sql_durations_ms": [1.0],
            "fingerprints": {},
        },
    },
    # 1111... has no text: the writer must skip it rather than invent one.
    "normalized": {"aaaaaaaaaaaaaaaa": "SELECT * FROM items WHERE id = ?", "bbbbbbbbbbbbbbbb": "SELECT ?"},
}


def test_sql_profile_rows_skip_fingerprints_without_text_and_gate_percentiles():
    fingerprints, rows = metrics_db.sql_profile_rows(SNAPSHOT)
    assert [fp for fp, _ in fingerprints] == ["aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"]
    by_fp = {row[2]: row for row in rows}
    assert set(by_fp) == {"aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"}
    scope, kind, _fp, scopes_seen, calls, max_per_scope, total_ms, p50, p95, max_ms = by_fp["aaaaaaaaaaaaaaaa"]
    assert (scope, kind, scopes_seen, calls, max_per_scope, total_ms) == ("core.inventory_list", "api", 3, 24, 8, 9.0)
    assert (p50, p95, max_ms) == (0.3, 0.3, 0.3)
    assert by_fp["bbbbbbbbbbbbbbbb"][8] is None, "6 samples are too few for a p95"


@pytest.mark.parametrize(
    ("values", "pct", "expected"),
    [([5.0], 50, 5.0), ([1.0, 2.0, 3.0, 4.0], 50, 2.0), (list(range(1, 11)), 90, 9.0), (list(range(1, 10)), 90, None),
     (list(range(1, 101)), 99, 99.0), (list(range(1, 100)), 99, None), ([], 50, None)],
)  # fmt: skip
def test_percentile_is_nearest_rank_and_needs_enough_samples(values, pct, expected):
    assert metrics_db.percentile([float(v) for v in values], pct) == expected


def test_scope_metrics_name_request_and_operation_latency_apart():
    api = metrics_db.scope_metrics(SNAPSHOT["scopes"]["core.inventory_list"])
    assert api["queries"] == 10 and api["repeat_max"] == 8 and api["http_p50_ms"] == 25.0
    assert "http_p90_ms" not in api, "3 samples are too few for a p90"
    assert api["pool_wait_ms"] == pytest.approx(0.1)
    dag = metrics_db.scope_metrics(SNAPSHOT["scopes"]["dag.traverse"])
    assert dag["op_p50_ms"] == 4.0 and not any(k.startswith("http_") for k in dag)


def test_record_perf_attaches_the_profile_to_the_same_run(metrics_env):
    _apply(metrics_env, SCHEMA_SQL)
    result = {"route": "/api/core/inventory", "kind": "api", "metrics": {"queries": 21.0, "backend_ms": 22.0},
              "over_budget": [], "over_ceiling": []}  # fmt: skip
    assert metrics_db.record_perf([result], sql_profile=SNAPSHOT) == "db (2 sql_profile rows)"
    (run_id, suite), = _query(metrics_env, "SELECT id, suite FROM perf_runs")  # fmt: skip
    assert suite == "perf_budgets"
    assert _query(metrics_env, "SELECT count(*) FROM perf_results WHERE run_id = %s", (run_id,)) == [(2,)]
    assert _query(metrics_env, "SELECT count(*) FROM sql_profile WHERE run_id = %s", (run_id,)) == [(2,)]
    # A second run re-uses the stored fingerprint text.
    assert metrics_db.record_perf([result], sql_profile=SNAPSHOT) == "db (2 sql_profile rows)"
    assert _query(metrics_env, "SELECT count(*) FROM sql_fingerprints") == [(2,)]


def test_latest_perf_run_ignores_newer_runs_from_other_suites(metrics_env):
    """A sweep or DAG-scale run lands in perf_runs too. perf_triage must still read the budget run, or
    the over-budget routes disappear from the triage until the next CI budget run."""
    _apply(metrics_env, SCHEMA_SQL)
    over = {"route": "/api/core/inventory", "kind": "api", "metrics": {"queries": 90.0},
            "over_budget": ["queries=90 > 40"], "over_ceiling": []}  # fmt: skip
    metrics_db.record_perf([over])
    for suite in ("sweep-api", "dag_scale"):
        metrics_db.record_sql_profile(SNAPSHOT, suite=suite)

    run = metrics_db.latest_perf_run()

    assert [(r["route"], r["over_budget"]) for r in run["results"]] == [("/api/core/inventory", ["queries"])]
    assert metrics_db.latest_perf_run(branch=run["branch"])["results"] == run["results"]


def test_record_perf_still_records_on_a_database_not_yet_migrated(metrics_env):
    _apply(metrics_env, PRE_SQLPROF_SCHEMA)
    result = {"route": "/core/home", "kind": "page", "metrics": {"queries": 9.0}, "over_budget": [],
              "over_ceiling": []}  # fmt: skip
    outcome = metrics_db.record_perf([result], sql_profile=SNAPSHOT)
    assert outcome.startswith("db (sql_profile skipped")
    assert _query(metrics_env, "SELECT route, metric, value FROM perf_results") == [("/core/home", "queries", 9.0)]


def test_record_sql_profile_stores_the_run_context(metrics_env):
    _apply(metrics_env, SCHEMA_SQL)
    run_id = metrics_db.record_sql_profile(
        SNAPSHOT,
        suite="dag_scale",
        dataset="synthetic-10x",
        dataset_rows={"inventory_items": 4670},
        concurrency=4,
        cache_state="cold",
        config={"sql_profile": "full", "pool_size": 5},
    )
    ((suite, dataset, rows, concurrency, cache, transport, cfg),) = _query(
        metrics_env,
        "SELECT suite, dataset, dataset_rows, concurrency, cache_state, db_transport, config FROM perf_runs "
        "WHERE id = %s",
        (run_id,),
    )
    assert (suite, dataset, rows, concurrency, cache, transport) == (
        "dag_scale", "synthetic-10x", {"inventory_items": 4670}, 4, "cold", "tcp"
    )  # fmt: skip
    assert cfg == {"sql_profile": "full", "pool_size": 5}
    metrics = dict(
        _query(metrics_env, "SELECT route || ':' || metric, value FROM perf_results WHERE run_id = %s", (run_id,))
    )
    assert metrics["dag.traverse:queries"] == 2 and metrics["core.inventory_list:repeat_max"] == 8
    assert _query(metrics_env, "SELECT count(*) FROM sql_profile WHERE run_id = %s", (run_id,)) == [(2,)]


@pytest.mark.parametrize("context", [{}, {"suite": "perf_budgets"}, {"suite": "sweep", "colour": "blue"}])
def test_record_sql_profile_refuses_a_missing_or_reserved_suite(context):
    with pytest.raises(ValueError):
        metrics_db.record_sql_profile(SNAPSHOT, run_provenance={}, **context)


def test_a_live_profile_round_trips_without_any_literal(metrics_env, clean_profiler_engine):
    from sqlalchemy import text

    from app.observability import sql_profile

    _apply(metrics_env, SCHEMA_SQL)
    eng = clean_profiler_engine
    sql_profile.install(eng, "full")
    with sql_profile.operation("raw.literals"), eng.connect() as conn:
        conn.execute(text("SELECT 'leak.me@example.com' AS e, 'aa0e8400-e29b-41d4-a716-446655440000' AS u, 31337"))
    run_id = metrics_db.record_sql_profile(sql_profile.snapshot(reset=True), suite="sweep")
    stored = json.dumps(
        _query(
            metrics_env,
            "SELECT f.normalized FROM sql_fingerprints f JOIN sql_profile p USING (fingerprint) WHERE p.run_id = %s",
            (run_id,),
        )  # fmt: skip
    )
    assert "SELECT ? AS e, ? AS u, ?" in stored
    for literal in ("leak.me", "aa0e8400", "31337"):
        assert literal not in stored


@pytest.fixture
def clean_profiler_engine():
    from sqlalchemy import create_engine

    from app.core.db import DATABASE_URL
    from app.observability import sql_profile

    previous = [(engine, sql_profile.mode()) for engine in list(sql_profile._ENGINES.values())]
    sql_profile.uninstall()
    sql_profile.reset()
    eng = create_engine(DATABASE_URL, hide_parameters=True)
    yield eng
    sql_profile.uninstall()
    sql_profile.reset()
    eng.dispose()
    for engine, mode in previous:
        sql_profile.install(engine, mode)


# --------------------------------------------------------------------------------------
# AC7: prune -- main runs 180 days, other runs 30, dry-run deletes nothing
# --------------------------------------------------------------------------------------


def _seed_prune(params: dict) -> None:
    sql = ["SET search_path = metrics;",
           "INSERT INTO sql_fingerprints (fingerprint, normalized) VALUES ('aaaaaaaaaaaaaaaa', 'SELECT ?');"]  # fmt: skip
    # (is_main, age in days): main 200/100, other 40/10
    for is_main, age in ((True, 200), (True, 100), (False, 40), (False, 10)):
        sql.append(
            f"INSERT INTO perf_runs (commit_sha, is_main, measured_at) VALUES ('c', {is_main}, now() - interval '{age} days');"
            "INSERT INTO perf_results (run_id, route, kind, metric, value) VALUES (currval('perf_runs_id_seq'), 'r', 'api', 'queries', 1);"
            "INSERT INTO sql_profile (run_id, scope, kind, fingerprint, scopes_seen, calls, max_per_scope, total_ms) VALUES "
            "(currval('perf_runs_id_seq'), 's1', 'api', 'aaaaaaaaaaaaaaaa', 1, 1, 1, 1),"
            "(currval('perf_runs_id_seq'), 's2', 'api', 'aaaaaaaaaaaaaaaa', 1, 1, 1, 1);"
        )  # fmt: skip
    _apply(params, "".join(sql))


def _runner(params):
    def run(sql: str) -> list[list[str]]:
        return [[str(c) for c in row] for row in _query(params, sql)]

    return run


def test_prune_dry_run_counts_and_deletes_nothing(scratch_db, capsys):
    _apply(scratch_db, SCHEMA_SQL)
    _seed_prune(scratch_db)
    assert metrics_db.cmd_prune(dry_run=True, main_days=180, other_days=30, runner=_runner(scratch_db)) == 0
    assert "would delete 2 main-run rows (> 180 days) and 2 other rows (> 30 days)" in capsys.readouterr().out
    assert _query(scratch_db, "SELECT count(*) FROM sql_profile") == [(8,)]


def test_prune_deletes_only_expired_profile_rows(scratch_db, capsys):
    _apply(scratch_db, SCHEMA_SQL)
    _seed_prune(scratch_db)
    assert metrics_db.cmd_prune(dry_run=False, main_days=180, other_days=30, runner=_runner(scratch_db)) == 0
    assert "deleted 2 main-run rows" in capsys.readouterr().out
    left = _query(
        scratch_db,
        "SELECT r.is_main, (now() - r.measured_at) < interval '150 days', count(*) FROM sql_profile p "
        "JOIN perf_runs r ON r.id = p.run_id GROUP BY 1, 2 ORDER BY 1, 2",
    )
    assert left == [(False, True, 2), (True, True, 2)]
    assert _query(scratch_db, "SELECT count(*) FROM perf_runs") == [(4,)], "runs are kept"
    assert _query(scratch_db, "SELECT count(*) FROM perf_results") == [(4,)], "results are kept"
    assert _query(scratch_db, "SELECT count(*) FROM sql_fingerprints") == [(1,)], "fingerprints are kept"
    # Running it again finds nothing left to delete.
    metrics_db.cmd_prune(dry_run=False, main_days=180, other_days=30, runner=_runner(scratch_db))
    assert "deleted 0 main-run rows (> 180 days) and 0 other rows" in capsys.readouterr().out


@pytest.mark.parametrize(("main_days", "other_days"), [(0, 30), (180, 0), (-1, 30)])
def test_prune_refuses_a_zero_window(main_days, other_days):
    with pytest.raises(ValueError):
        metrics_db.prune_sql(main_days=main_days, other_days=other_days, dry_run=True)


def test_check_does_not_require_the_new_tables_yet(metrics_env, capsys):
    _apply(metrics_env, SCHEMA_SQL)
    _apply(metrics_env, "DROP TABLE metrics.sql_profile; DROP TABLE metrics.sql_fingerprints;")
    # cmd_check counts only the original seven tables as required (the live DB is migrated by hand).
    for table in metrics_db.REQUIRED_TABLES:
        if table not in ("perf_runs", "perf_results"):
            _apply(metrics_env, f"CREATE TABLE IF NOT EXISTS metrics.{table} (id int)")
    assert metrics_db.cmd_check() == 0
    out = capsys.readouterr().out
    assert "sql_fingerprints, sql_profile not created yet" in out and "schema complete" in out
