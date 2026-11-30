"""Every guard of the EXPLAIN (ANALYZE, BUFFERS) helper refuses before anything reaches a server.

scripts/sql_explain.py (PERF-SQLPROF-DETECT, assessment 3c). The fake connection records every statement it
is sent, so "refused" is proven by an empty log, and the happy path by the exact transaction shape.
"""

from __future__ import annotations

import pytest

from scripts import sql_explain as x
from scripts.sql_sweep import SWEEP_DB_MARK

DB = "workflow-engine-test_sqlsweep_ab12cd34"
WORKER = "sqlsweep_ab12cd34"


class _Cursor:
    def __init__(self, log, read_only="on", fail_on=None):
        self.log, self.read_only, self.fail_on, self._last = log, read_only, fail_on, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.log.append(sql if params is None else (sql, params))
        self._last = sql if isinstance(sql, str) else "SELECT (composed)"
        if self.fail_on and self.fail_on in sql:
            raise RuntimeError("statement timeout")

    def fetchone(self):
        if self._last.startswith("SHOW transaction_read_only"):
            return (self.read_only,)
        if self._last.startswith("EXPLAIN"):
            return ([{"Plan": {"Node Type": "Seq Scan"}}],)
        if "FROM organisations o" in self._last:
            return ("org-1",)
        return ("value-1",)


class _Conn:
    def __init__(self, **kw):
        self.log: list = []
        self.kw = kw
        self.autocommit = False

    def cursor(self):
        return _Cursor(self.log, **self.kw)

    def rollback(self):
        self.log.append("rollback()")


@pytest.fixture(autouse=True)
def _local_env(monkeypatch):
    for var in ("GITLAB_CI", "CI", "ENVIRONMENT"):
        monkeypatch.delenv(var, raising=False)


def _seed(conn=None, db=DB):
    return x.SeedPool(conn or _Conn(), db)


# ---- guard 1: the statement -------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE inventory_items SET quantity=? WHERE id = ?",
        "INSERT INTO entity_events (id) VALUES (?...)",
        "DELETE FROM lot_holds WHERE id = ?",
        "WITH gone AS (DELETE FROM sql_profile WHERE run_id = ? RETURNING run_id) SELECT count(*) FROM gone",
        "WITH x AS (UPDATE t SET a = ? RETURNING a) SELECT * FROM x",
        "SELECT * FROM inventory_items WHERE id = ? FOR UPDATE",
        "SELECT * FROM inventory_items WHERE id = ? FOR NO KEY UPDATE",
        "SELECT * FROM inventory_items FOR SHARE",
        "SELECT * INTO new_table FROM inventory_items",
        "SELECT 1; DROP TABLE inventory_items",
        "SELECT pg_advisory_xact_lock(?...)",
        "SELECT set_config(?, ?, true)",
        "SELECT nextval(?)",
        "SELECT pg_sleep(?)",
        "TRUNCATE inventory_items",
        "EXPLAIN ANALYZE DELETE FROM t",
        "",
        "SELECT " + "a, " * 2000,  # truncated by the profiler
    ],
)
def test_statement_guard_refuses_anything_that_could_write_lock_or_was_truncated(sql):
    with pytest.raises(x.GuardError):
        x.check_statement(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT inventory_items.id FROM inventory_items WHERE inventory_items.org_id = ?::UUID LIMIT ?",
        "WITH recent AS (SELECT id FROM perf_runs ORDER BY id DESC LIMIT ?) SELECT * FROM recent",
        "select updated_at, created_at from t where last_update > ?",  # word boundaries, not substrings
    ],
)
def test_statement_guard_accepts_plain_reads(sql):
    assert x.check_statement(sql)


# ---- guard 2: the database --------------------------------------------------------------


@pytest.mark.parametrize(
    ("dbname", "worker", "comment"),
    [
        ("workflow-engine-test", WORKER, SWEEP_DB_MARK),  # the shared DB
        ("workflow-engine-test_other_worker", WORKER, SWEEP_DB_MARK),  # someone else's private DB
        ("workflow-engine-test_gw0", "gw0", SWEEP_DB_MARK),  # a pytest-xdist worker's DB
        (DB, WORKER, None),  # private, but not made (and seeded) by the sweep
        (DB, WORKER, "a branch's migration DB"),
        ("bize_dev", WORKER, SWEEP_DB_MARK),
        (DB, "Bad-Name!", SWEEP_DB_MARK),
    ],
)
def test_database_guard_refuses_all_but_the_sweeps_private_copy(dbname, worker, comment):
    with pytest.raises(x.GuardError):
        x.check_database(dbname, worker, comment)


def test_database_guard_accepts_the_sweeps_private_copy():
    x.check_database(DB, WORKER, SWEEP_DB_MARK)


@pytest.mark.parametrize(("var", "value"), [("GITLAB_CI", "true"), ("CI", "1"), ("ENVIRONMENT", "production")])
def test_environment_guard_refuses_ci_and_non_local(monkeypatch, var, value):
    monkeypatch.setenv(var, value)
    with pytest.raises(x.GuardError):
        x.check_environment()


# ---- guard 3: parameters ----------------------------------------------------------------


def test_a_seed_value_cannot_be_made_by_hand():
    with pytest.raises(x.GuardError):
        x.SeedValue("00000000-0000-0000-0000-000000000000", "typed", DB)


def test_bind_refuses_literals_typed_by_the_caller():
    with pytest.raises(x.GuardError, match="synthetic seed only"):
        x.bind("SELECT * FROM t WHERE org_id = ?", ["a real customer id"], DB)


def test_bind_refuses_a_value_sampled_from_another_database():
    value = _seed(db="workflow-engine-test_elsewhere").pick("organisations.id")
    with pytest.raises(x.GuardError, match="another database"):
        x.bind("SELECT * FROM t WHERE org_id = ?", [value], DB)


def test_bind_refuses_a_parameter_count_mismatch():
    value = _seed().pick("organisations.id")
    with pytest.raises(x.GuardError):
        x.bind("SELECT * FROM t WHERE a = ? AND b = ?", [value], DB)


def test_seed_pool_refuses_anything_but_table_dot_column():
    with pytest.raises(x.GuardError):
        _seed().pick("inventory_items; DROP TABLE x")


def test_bind_maps_lists_and_limits():
    pool = _seed()
    org, item = pool.pick("organisations.id"), pool.pick("inventory_items.id")
    query, params = x.bind("SELECT * FROM t WHERE org_id = ?::UUID AND id IN (?...) LIMIT ? OFFSET ?", [org, item], DB)
    assert query == "SELECT * FROM t WHERE org_id = %s::UUID AND id IN %s LIMIT 100 OFFSET 0"
    assert params == ["value-1", ("value-1",)]  # the fake returns value-1 for every seed pick


# ---- guard 4: the transaction -----------------------------------------------------------


def _explain(conn, sql="SELECT * FROM t WHERE org_id = ?", values=None, **kw):
    values = values if values is not None else [_seed().pick("organisations.id")]
    return x.explain(
        conn, sql, values, dbname=kw.get("dbname", DB), worker=WORKER, comment=kw.get("comment", SWEEP_DB_MARK)
    )


def test_explain_runs_read_only_with_a_timeout_and_always_rolls_back():
    conn = _Conn()
    plan = _explain(conn)
    assert plan == [{"Plan": {"Node Type": "Seq Scan"}}]
    assert conn.autocommit is True
    assert conn.log[0] == "rollback()"  # any implicit transaction is closed before autocommit
    sent = conn.log[1:]
    assert sent[0] == "BEGIN READ ONLY"
    assert sent[1] == "SET LOCAL statement_timeout = '2s'"
    assert sent[2] == "SHOW transaction_read_only"
    assert sent[3][0].startswith("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT")
    assert sent[-1] == "ROLLBACK"


def test_explain_rolls_back_when_the_statement_fails():
    conn = _Conn(fail_on="EXPLAIN")
    with pytest.raises(RuntimeError):
        _explain(conn)
    assert conn.log[-1] == "ROLLBACK"


def test_explain_refuses_when_the_transaction_is_not_read_only():
    conn = _Conn(read_only="off")
    with pytest.raises(x.GuardError, match="not read-only"):
        _explain(conn)
    assert not any(isinstance(s, tuple) and s[0].startswith("EXPLAIN") for s in conn.log)
    assert conn.log[-1] == "ROLLBACK"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sql": "DELETE FROM t WHERE org_id = ?"},
        {"dbname": "workflow-engine-test"},
        {"comment": None},
        {"values": ["typed"]},
    ],
)
def test_every_guard_refuses_before_any_statement_is_sent(kwargs):
    conn = _Conn()
    with pytest.raises(x.GuardError):
        _explain(conn, **kwargs)
    assert conn.log == []
