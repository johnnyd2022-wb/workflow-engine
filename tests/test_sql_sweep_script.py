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


@pytest.mark.parametrize("env", ["production", "test"])
def test_refuses_any_environment_but_local(monkeypatch, env):
    monkeypatch.setenv("ENVIRONMENT", env)
    with pytest.raises(SystemExit, match="Refusing to run"):
        sql_sweep.main(["--suite", "dag"])


def test_refuses_a_worker_name_that_could_escape_the_private_db(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    with pytest.raises(SystemExit, match="--worker"):
        sql_sweep.main(["--worker", "x; DROP"])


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
            "scopes": {"core.list_inventory": scope},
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
    assert "| 30 | `core.list_inventory` | `0123456789abcdef` |" in report
