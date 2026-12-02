"""scripts/sql_sweep.py and tests/e2e/sql_sweep.py: the parts that decide safety and coverage (spec sql-sweep).

AC4: only GETs are replayed. AC6: never production, always the private DB, every child gets the worker.
AC7: the coverage inventory is computed from the run, with a reason for everything not visited.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import sql_sweep  # noqa: E402

from tests.e2e import sql_sweep as browser_sweep  # noqa: E402


@pytest.fixture(autouse=True)
def no_real_sweep(monkeypatch):
    """A test that calls main() must be stopped by a guard. If a guard regresses, fail here, before the sweep
    creates, drops or migrates any database."""

    def reached(worker):
        pytest.fail(f"main() got past its guards and would sweep with worker {worker!r}")

    monkeypatch.setattr(sql_sweep, "_db_config", reached)


@pytest.mark.parametrize("env", ["production", "test"])
def test_refuses_any_environment_but_local(monkeypatch, env):
    monkeypatch.setenv("ENVIRONMENT", env)
    with pytest.raises(SystemExit, match="Refusing to run"):
        sql_sweep.main(["--suite", "dag"])


def test_refuses_a_worker_name_that_could_escape_the_private_db(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    with pytest.raises(SystemExit, match="--worker"):
        sql_sweep.main(["--worker", "x; DROP"])


@pytest.mark.parametrize("worker", ["gw0", "gw12"])
def test_refuses_a_pytest_xdist_worker_name(monkeypatch, worker):
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    with pytest.raises(SystemExit, match="pytest-xdist"):
        sql_sweep.main(["--worker", worker])


def test_default_worker_is_per_checkout_and_valid():
    """Two worktrees sweeping at once get two DBs; the old fixed `sqlsweep` made them drop each other's."""
    assert sql_sweep.DEFAULT_WORKER != "sqlsweep"
    assert sql_sweep.DEFAULT_WORKER.startswith("sqlsweep_")
    sql_sweep.check_worker(sql_sweep.DEFAULT_WORKER)  # does not exit


def _admin_db(name: str) -> dict:
    from app.utils.config_loader import config

    return {
        "host": config.db_host,
        "port": config.db_port,
        "user": config.db_user,
        "password": config.db_password,
        "name": name,
    }


def _wait_for_no_connections(admin, name: str, timeout: float = 10.0) -> None:
    import time

    deadline = time.monotonic() + timeout
    while True:
        with admin.cursor() as cur:
            cur.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = %s", (name,))
            if cur.fetchone()[0] == 0:
                return
        if time.monotonic() > deadline:
            raise AssertionError(f"{name} still has connections after {timeout}s")
        time.sleep(0.05)


def test_never_drops_a_db_it_did_not_create_or_that_is_in_use():
    """m1 (MR !784): a --worker naming someone else's DB, or a DB with live connections, fails loudly."""
    import uuid

    import psycopg2
    from psycopg2 import sql

    db = _admin_db(f"workflow-engine-test_sweeptest_{uuid.uuid4().hex[:8]}")
    ident = sql.Identifier(db["name"])
    admin = sql_sweep._admin_connect(db)
    try:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(ident))
        # A branch's or pytest's private DB: no sweep mark.
        with pytest.raises(SystemExit, match="didn't create it"):
            sql_sweep.create_private_db(db)
        # A sweep's DB that another sweep is connected to.
        with admin.cursor() as cur:
            cur.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(ident, sql.Literal(sql_sweep.SWEEP_DB_MARK)))
        other = sql_sweep._admin_connect(db, db["name"])
        try:
            with pytest.raises(SystemExit, match="live connection"):
                sql_sweep.create_private_db(db)
            with pytest.raises(psycopg2.errors.ObjectInUse):
                sql_sweep.drop_private_db(db)  # no FORCE: the other session is not killed
            assert not other.closed
            with other.cursor() as cur:
                cur.execute("SELECT 1")
        finally:
            other.close()
        # close() returns before the server backend has exited; wait until Postgres no longer
        # lists the connection, or the next step can still see it as live (flaky on busy CI).
        _wait_for_no_connections(admin, db["name"])
        # Idle and marked: the sweep may recreate it, and the new one carries the mark.
        sql_sweep.create_private_db(db)
        with admin.cursor() as cur:
            assert sql_sweep._existing_db(cur, db["name"]) == (sql_sweep.SWEEP_DB_MARK, 0)
        sql_sweep.drop_private_db(db)
        with admin.cursor() as cur:
            assert sql_sweep._existing_db(cur, db["name"]) is None
    finally:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(ident))
        admin.close()


def test_dataset_rows_are_never_recorded_as_all_zeros():
    """m3: zeros would make DETECT's scaling slope divide by zero; record None instead."""
    assert sql_sweep.dataset_rows_or_none({"processes": 0, "executions": 0}) is None
    assert sql_sweep.dataset_rows_or_none({}) is None
    assert sql_sweep.dataset_rows_or_none(None) is None
    assert sql_sweep.dataset_rows_or_none({"processes": 3, "executions": 0}) == {"processes": 3, "executions": 0}


def test_report_and_browser_share_one_backend_types_list():
    assert sql_sweep.BACKEND_TYPES is browser_sweep.BACKEND_TYPES
    assert "websocket" in sql_sweep.BACKEND_TYPES


def test_every_child_gets_the_private_db_worker_full_profiling_and_no_cache(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "local")
    env = sql_sweep.child_env("sqlsweep", SQL_SWEEP_OUT="/tmp/out")
    assert "ENVIRONMENT" not in env  # an empty or test ENVIRONMENT breaks or hangs config loading
    assert env["PYTEST_XDIST_WORKER"] == "sqlsweep"
    assert (env["BIZE_SQL_PROFILE"], env["BIZE_CACHE_ENABLED"], env["SQL_SWEEP"]) == ("full", "0", "1")
    assert env["SQL_SWEEP_OUT"] == "/tmp/out"


def test_db_transport_is_read_from_the_host():
    assert sql_sweep.db_transport("localhost") == "tcp"
    assert sql_sweep.db_transport("/var/run/postgresql") == "unix"


def test_rules_are_normalised_so_labels_and_converters_match():
    assert sql_sweep._norm_rule("/core/contracts/<uuid:order_id>") == "/core/contracts/<>"
    assert sql_sweep._norm_rule("/core/contracts/<order_id>") == "/core/contracts/<>"
    assert sql_sweep._norm_rule("/core/inventory/dispose/confirm?x=1") == "/core/inventory/dispose/confirm"
    assert sql_sweep._norm_rule("/") == "/"


def test_coverage_marks_visited_failed_excluded_and_missing():
    pages = {
        "client": [
            {"label": "/core", "status": 200, "error": None, "requests": []},
            {"label": "/crm/customers/<contact_id>", "status": 500, "error": None, "requests": []},
        ]
    }
    rules = ["/core", "/crm/customers/<>", "/pricing", "/core/brand-new-page"]
    rows = {row["rule"]: row for row in sql_sweep.coverage(pages, rules)["rows"]}
    assert rows["/core"]["state"] == "visited"
    assert rows["/crm/customers/<>"]["state"] == "failed"
    assert rows["/pricing"]["state"] == "excluded" and rows["/pricing"]["why"]
    assert rows["/core/brand-new-page"]["state"] == "missing", "a new page nobody visits must show up as missing"


def _request(method, path, query="", resource_type="fetch", status=200):
    return {
        "request_id": browser_sweep.request_id(),
        "method": method,
        "path": path,
        "query": query,
        "resource_type": resource_type,
        "status": status,
    }


def test_api_replay_list_is_gets_only_and_lists_every_write(monkeypatch):
    state = browser_sweep.SweepState()
    state.pages = [
        {
            "label": "/core",
            "requests": [
                _request("GET", "/api/core/inventory", "view=compact"),
                _request("GET", "/api/core/inventory", "view=full"),  # same keys: one URL is enough
                _request("GET", "/api/core/inventory", "view=compact&q=x"),  # different keys: kept
                _request("POST", "/api/core/inventory/wastage"),
                _request("GET", "/api/core/broken", status=500),
                _request("GET", "/core", resource_type="document"),
                _request("GET", "/ui/shared/app.js", resource_type="script"),
            ],
        }
    ]
    monkeypatch.setattr(browser_sweep, "STATE", state)
    urls, writes = browser_sweep.discovered_api_urls(["/api/core/processes", "/api/core/inventory?view=other"])
    assert urls == [
        "/api/core/inventory?view=compact",
        "/api/core/inventory?view=compact&q=x",
        "/api/core/processes",
    ]
    assert [(w["method"], w["path"], w["page"]) for w in writes] == [("POST", "/api/core/inventory/wastage", "/core")]


def test_request_ids_pass_the_middlewares_safe_id_check():
    from app.observability.middleware import incoming_request_id

    rid = browser_sweep.request_id()
    assert incoming_request_id(rid) == rid


def test_report_is_built_from_the_saved_run(tmp_path, monkeypatch):
    monkeypatch.setattr(sql_sweep, "RAW_ROOT", tmp_path)
    raw = tmp_path / "2026-12-01" / "fixture"
    raw.mkdir(parents=True)
    joined, unjoined = browser_sweep.request_id(), browser_sweep.request_id()
    scope = {
        "kind": "api",
        "scopes_seen": 1,
        "calls": 40,
        "max_per_scope": 40,
        "sql_ms": 12.0,
        "errors": 0,
        "pool_wait_ms": 0.0,
        "durations_ms": [30.0],
        "sql_durations_ms": [12.0],
        "fingerprints": {"0123456789abcdef": {"calls": 30, "scopes": 1, "max_per_scope": 30, "total_ms": 9.0}},
    }
    pages = {
        "rules": ["/core", "/pricing"],
        "dataset_rows": {"executions": 0},
        "client": [
            {
                "label": "/core",
                "status": 200,
                "error": None,
                "requests": [
                    {**_request("GET", "/api/core/inventory"), "request_id": joined},
                    {**_request("GET", "/api/core/changes"), "request_id": unjoined},
                ],
            }
        ],
        "requests": [{"request_id": joined, "scope": "core.list_inventory", "queries": 40, "sql_ms": 12.0}],
        "snapshot": {
            "scopes": {"core.list_inventory": scope, "unscoped": {**scope, "kind": "op", "calls": 365}},
            "normalized": {"0123456789abcdef": "SELECT * FROM inventory_items WHERE id = ?"},
        },
    }
    (raw / "pages.json").write_text(json.dumps(pages))
    (raw / "recorded.json").write_text(json.dumps({"pages": 4242}))
    report = sql_sweep.build_report("2026-12-01", "abcdef1234567890")
    assert "| fixture | sweep-pages | 4242 |" in report
    assert "1/1 core page routes visited cleanly" in report
    assert "| `/core` | visited | `core.list_inventory` (40), 1 not joined | partial |" in report
    assert "| `/pricing` | excluded |" in report
    assert "365 statements ran outside any request scope (`unscoped`)" in report
    assert "whether or not that scope ran any statements" in report
    assert "| 30 | `core.list_inventory` | `0123456789abcdef` |" in report
