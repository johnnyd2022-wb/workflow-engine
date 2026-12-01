"""Deterministic tests for the advisory SQL detection (scripts/sql_detect.py, PERF-SQLPROF-DETECT).

The oracle rows are shaped from the real 2026-12-01 sweep (bize_dev runs 673 and 677): the sales reconcile
runs 3 statements per invoice x 1000, FIFO 9 per consumed lot x 500, costing stock-value 2 x 183. If the
grouping or thresholds drift so that one of them stops surfacing, these tests go red.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import sql_detect as d

BUDGETS = json.loads((Path(__file__).resolve().parents[1] / ".agents" / "perf" / "budgets.json").read_text())
CFG = d.thresholds(BUDGETS)
API_SUITE = "sweep-api"
TEN_X = "synthetic-10x"


def _fp(i: int) -> str:
    return f"{i:016x}"


def _rows(scope, kind, counts, *, run_id=1, seen=1, start=0, total_ms=1.0, p95=None, max_ms=None):
    return [
        {
            "run_id": run_id,
            "scope": scope,
            "kind": kind,
            "fingerprint": _fp(start + i),
            "scopes_seen": seen,
            "calls": n * seen,
            "max_per_scope": n,
            "total_ms": total_ms,
            "p50_ms": None,
            "p95_ms": p95,
            "max_ms": max_ms,
        }
        for i, n in enumerate(counts)
    ]


def _oracle_profile():
    rows = []
    rows += _rows("dag.sales_reconcile[executions=1000,lots=5000]", "dag", [1000, 1000, 1000, 1, 1, 1], start=0)
    rows += _rows("dag.fifo_consume[executions=1000,lots=5000]", "dag", [500] * 9 + [1, 1], start=100)
    rows += _rows("dag.fifo_consume[executions=10,lots=100]", "dag", [10] * 9 + [1, 1], start=100)
    rows += _rows("costing.get_stock_value", "api", [183, 183, 5, 5, 5, 5, 1, 1], start=200)
    rows += _rows("auth.get_current_user", "api", [1, 1, 1], start=300, seen=90)
    rows += _rows("unscoped", "op", [5000], start=400)
    return rows


def test_thresholds_come_from_the_budgets_detect_block():
    assert BUDGETS["detect"]["repeat"]["min_per_scope"] == CFG["repeat"]["min_per_scope"]
    assert "_doc" not in CFG
    custom = d.thresholds({"detect": {"repeat": {"min_per_scope": 50, "_why": "x"}}})
    assert custom["repeat"] == {"min_per_scope": 50, "cluster_tolerance": 0.05}


def test_the_three_known_hotspots_surface_as_loop_bodies():
    cands = d.repeat_candidates(_oracle_profile(), {}, CFG)
    found = {(c["scope"], c["per_item"], c["items"]) for c in cands}
    assert ("dag.sales_reconcile[executions=1000,lots=5000]", 3, 1000) in found  # 3 per invoice
    assert ("dag.fifo_consume[executions=1000,lots=5000]", 9, 500) in found  # 9 per lot
    assert ("costing.get_stock_value", 2, 183) in found  # 183 repeats
    assert ("costing.get_stock_value", 4, 5) in found  # a second, smaller loop body in the same scope
    assert all(c["label"] == "candidate" for c in cands)
    assert cands[0]["loop_statements"] == 4500  # ranked by what batching could save


def test_repeats_under_the_threshold_and_unscoped_statements_are_not_candidates():
    cands = d.repeat_candidates(_oracle_profile(), {}, CFG)
    scopes = {c["scope"] for c in cands}
    assert "auth.get_current_user" not in scopes
    assert "unscoped" not in scopes
    strict = d.thresholds({"detect": {"repeat": {"min_per_scope": 200}}})
    assert {c["scope"] for c in d.repeat_candidates(_oracle_profile(), {}, strict)} == {
        "dag.sales_reconcile[executions=1000,lots=5000]",
        "dag.fifo_consume[executions=1000,lots=5000]",
    }


def test_near_equal_repeat_counts_cluster_into_one_loop_body():
    rows = _rows("x", "api", [100, 99, 98, 50])
    cands = d.repeat_candidates(rows, {}, CFG)
    assert [(c["per_item"], c["items"]) for c in cands] == [(3, 100), (1, 50)]


def test_worst_size_only_keeps_the_largest_dag_size():
    cands = d.worst_size_only(d.repeat_candidates(_oracle_profile(), {}, CFG))
    fifo = [c for c in cands if c["scope"].startswith("dag.fifo_consume")]
    assert len(fifo) == 1 and fifo[0]["items"] == 500


def test_split_scope_parses_sizes():
    assert d.split_scope("dag.fifo_consume[executions=10,lots=100]") == (
        "dag.fifo_consume",
        {"executions": 10.0, "lots": 100.0},
    )
    assert d.split_scope("core.list_inventory") == ("core.list_inventory", {})


def test_dag_scaling_reports_the_slope_per_unit():
    metrics = {
        "dag.sales_reconcile[executions=10,lots=100]": {"queries": 33.0},
        "dag.sales_reconcile[executions=100,lots=1000]": {"queries": 303.0},
        "dag.sales_reconcile[executions=1000,lots=5000]": {"queries": 3003.0},
        "dag.reconcile_reduce_only[executions=10,lots=100]": {"queries": 13.0},
        "dag.reconcile_reduce_only[executions=1000,lots=5000]": {"queries": 13.0},
    }
    out = d.dag_scaling(metrics, CFG)
    assert [r["scope"] for r in out] == ["dag.sales_reconcile"]  # the flat operation is not a candidate
    assert out[0]["slope_per_unit"]["executions"] == 3.0  # 3 statements per invoice


def test_dataset_scaling_compares_tiers_per_1k_rows():
    small = {"run": {"suite": "sweep-api", "dataset": "fixture", "dataset_rows": None}, "metrics": {}}
    large = {"run": {"suite": "sweep-api", "dataset": "synthetic-10x", "dataset_rows": {"a": 40000, "b": 4740}}}
    small["metrics"] = {
        "costing.get_stock_value": {"queries": 32.0},
        "flat": {"queries": 9.0},
        "tiny": {"queries": 2.0},
    }
    large["metrics"] = {
        "costing.get_stock_value": {"queries": 402.0},
        "flat": {"queries": 9.0},
        "tiny": {"queries": 4.0},
    }
    out = d.dataset_scaling(small, large, CFG)
    assert [r["scope"] for r in out] == ["costing.get_stock_value"]  # +2 is under min_delta
    assert out[0]["per_1k_rows"] == pytest.approx(370 * 1000 / 44740, abs=1e-3)


def test_slow_uses_p95_when_stored_and_says_max_otherwise():
    rows = _rows("a", "api", [1], p95=80.0, max_ms=90.0) + _rows("b", "api", [1], start=5, max_ms=70.0)
    rows += _rows("c", "api", [1], start=9, p95=10.0, max_ms=500.0)
    out = d.slow_fingerprints(rows, {}, CFG)
    assert [(r["scope"], r["basis"], r["ms"]) for r in out] == [("a", "p95", 80.0), ("b", "max", 70.0)]


def test_sql_share_needs_both_share_and_enough_wall_time():
    metrics = {
        "bound": {"sql_p50_ms": 70.0, "http_p50_ms": 100.0},
        "fast": {"sql_p50_ms": 9.0, "http_p50_ms": 10.0},
        "python": {"sql_p50_ms": 10.0, "http_p50_ms": 100.0},
        "op": {"sql_p50_ms": 30.0, "op_p50_ms": 40.0},
    }
    assert {r["scope"] for r in d.sql_share(metrics, CFG)} == {"bound", "op"}


def _run(i, suite="sweep-api", dataset="fixture", cache="off", *, main=False, sha=None, at=None):
    return {
        "id": i,
        "suite": suite,
        "dataset": dataset,
        "cache_state": cache,
        "is_main": main,
        "commit_sha": sha or f"sha{i}",
        "measured_at": at or f"2026-11-{i:02d}T00:00:00",
        "branch": "main" if main else "x",
        "dataset_rows": None,
    }


def test_baselines_are_partitioned_and_never_include_the_head_or_non_main_runs():
    runs = [
        _run(1, main=True),
        _run(2, main=False),
        _run(3, main=True),
        _run(4, dataset="synthetic-10x", main=True),
        _run(5, cache="warm", main=True),
        _run(6, main=True),  # newest fixture/off: the head
    ]
    plan = {p["partition"]: p for p in d.heads_and_baselines(runs, lambda r: r["is_main"])}
    fixture = plan[("sweep-api", "fixture", "off")]
    assert fixture["head"]["id"] == 6
    assert [r["id"] for r in fixture["baseline"]] == [3, 1]  # tier, cache state and non-main runs stay out
    assert [r["id"] for r in plan[(API_SUITE, TEN_X, "off")]["baseline"]] == []
    assert len(plan) == 3


def test_scope_regression_uses_the_gate_rule_and_reports_timings_without_gating():
    base_small = [{"s": {"queries": 10.0, "http_p50_ms": 20.0}}]
    out = d.scope_regressions({"s": {"queries": 12.0, "http_p50_ms": 60.0}}, base_small, CFG)
    assert out["queries"] == []  # 12 is within max(12.5, 12)
    out = d.scope_regressions({"s": {"queries": 13.0, "http_p50_ms": 60.0}}, base_small, CFG)
    assert [(r["scope"], r["baseline"], r["head"]) for r in out["queries"]] == [("s", 10.0, 13.0)]
    assert out["timings"] == [{"scope": "s", "metric": "http_p50_ms", "baseline": 20.0, "head": 60.0}]


def test_scope_regression_lists_improvements_and_new_scopes_separately():
    base = [{"s": {"queries": 20.0}}]
    out = d.scope_regressions({"s": {"queries": 10.0}, "new": {"queries": 7.0}}, base, CFG)
    assert out["queries"] == []
    assert [r["scope"] for r in out["improved"]] == ["s"]
    assert out["new_scopes"] == [{"scope": "new", "statements": 7.0}]
    assert d.scope_regressions({"s": {"queries": 99.0}}, [], CFG)["queries"] == []  # no baseline, no verdict


def test_fingerprint_regressions_find_worse_and_new_repeats():
    base = [_rows("s", "api", [1, 3])]
    head = _rows("s", "api", [1, 30]) + _rows("s", "api", [6], start=7) + _rows("brand_new", "api", [50], start=9)
    out = d.fingerprint_regressions(head, base, {}, CFG)
    assert [(r["fingerprint"], r["baseline"], r["head"]) for r in out["worse"]] == [(_fp(1), 3.0, 30)]
    assert [(r["fingerprint"], r["head"]) for r in out["new"]] == [(_fp(7), 6)]  # a new scope is not a regression


def test_top_scopes_score_is_sql_per_call_times_frequency_and_pages_win_over_replay():
    runs = [_run(1, suite="sweep-pages"), _run(2, suite="sweep-api")]
    profile = _rows("hot", "api", [1], run_id=1, seen=100, total_ms=200.0)
    profile += _rows("hot", "api", [1], run_id=2, seen=5, total_ms=50.0)
    profile += _rows("rare", "api", [1], run_id=2, seen=5, total_ms=500.0, start=3)
    rows = d.top_scopes(runs, profile, 10)
    by_scope = {r["scope"]: r for r in rows}
    assert by_scope["hot"]["suite"] == "sweep-pages" and by_scope["hot"]["score"] == 200.0  # 2 ms x 100
    assert by_scope["rare"]["score"] == 100.0  # replay-only: 100 ms x frequency 1
    assert len([r for r in rows if r["scope"] == "hot"]) == 1


def test_coverage_gaps_lists_unprofiled_get_endpoints():
    gaps = d.coverage_gaps({"a.one": "/api/a", "b.two": "/api/b/<id>"}, {"a.one"})
    assert gaps == [{"endpoint": "b.two", "rule": "/api/b/<id>"}]


def test_analyse_end_to_end_on_oracle_data():
    runs = [
        _run(10, suite="dag_scale", main=True),
        _run(11, suite="dag_scale", main=True, at="2026-11-30T00:00:00"),
        _run(12, suite="perf_budgets", cache="absent", main=True),
    ]
    plan = d.heads_and_baselines(runs, lambda r: r["is_main"])
    profile = [{**r, "run_id": 11} for r in _oracle_profile()]
    results = [
        {
            "run_id": 11,
            "scope": "dag.sales_reconcile[executions=10,lots=100]",
            "kind": "dag",
            "metric": "queries",
            "value": 33.0,
        },
        {
            "run_id": 11,
            "scope": "dag.sales_reconcile[executions=1000,lots=5000]",
            "kind": "dag",
            "metric": "queries",
            "value": 3003.0,
        },
        {
            "run_id": 10,
            "scope": "dag.sales_reconcile[executions=1000,lots=5000]",
            "kind": "dag",
            "metric": "queries",
            "value": 303.0,
        },
    ]
    out = d.analyse({"plan": plan, "results": results, "profile": profile, "texts": {}}, CFG, api_endpoints={})
    assert {(c["per_item"], c["items"]) for c in out["candidates"]} >= {(3, 1000), (9, 500), (2, 183)}
    assert [r["scope"] for r in out["scaling"]] == ["dag.sales_reconcile"]
    dag_delta = next(x for x in out["deltas"] if x["partition"]["suite"] == "dag_scale")
    assert dag_delta["baseline_runs"] == [10]
    assert dag_delta["scopes"]["queries"][0]["head"] == 3003.0
    assert out["coverage_gaps"] == []


# ---- the gate's baseline, partitioned --------------------------------------------------


class _FakeSession:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def __call__(self):
        import contextlib

        fake = self

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                fake.calls.append((sql, params))

            def fetchall(self):
                return fake.rows

        class Conn:
            def cursor(self):
                return Cur()

        return contextlib.nullcontext(Conn())


def test_perf_baseline_defaults_to_the_perf_test_partition(monkeypatch):
    from scripts import metrics_db

    fake = _FakeSession([("/core", "queries", 6.0, 20)])
    monkeypatch.setattr(metrics_db, "session", fake)
    assert metrics_db.perf_baseline() == {("/core", "queries"): (6.0, 20)}
    sql, params = fake.calls[0]
    assert params == ("perf_budgets", "fixture", "absent", 20)
    assert "is_main" in sql and "suite = %s AND dataset = %s AND cache_state = %s" in sql
    assert "percentile_cont(0.5)" in sql and "LIMIT %s" in sql


def test_perf_baseline_partition_keeps_tiers_apart(monkeypatch):
    from scripts import metrics_db

    fake = _FakeSession([])
    monkeypatch.setattr(metrics_db, "session", fake)
    metrics_db.perf_baseline(suite=API_SUITE, dataset=TEN_X, cache_state="off")
    assert fake.calls[0][1] == (API_SUITE, TEN_X, "off", 20)


# ---- config override for the throwaway pg_stat_statements server ------------------------


@pytest.mark.parametrize(
    ("env", "worker", "expected"),
    [("local", "sqlsweep_x", ("127.0.0.1", 55432)), ("local", None, None), ("production", "sqlsweep_x", None)],
)
def test_private_db_override_only_moves_a_private_local_db(monkeypatch, env, worker, expected):
    from app.utils.config_loader import config

    monkeypatch.setattr(config, "_environment", env)
    monkeypatch.setenv("BIZE_PRIVATE_DB_HOST", "127.0.0.1")
    monkeypatch.setenv("BIZE_PRIVATE_DB_PORT", "55432")
    if worker:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)
    else:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    got = (config.db_host, config.db_port)
    if expected:
        assert got == expected
    else:
        assert got != ("127.0.0.1", 55432)


def test_timings_compare_only_runs_on_the_same_db_server():
    runs = [
        {**_run(1, main=True), "config": None},  # shared server (older runs have no db_server)
        {**_run(2), "config": {"db_server": "throwaway-pgss"}},
    ]
    plan = d.heads_and_baselines(runs, lambda r: r["is_main"])
    results = [
        {"run_id": 1, "scope": "s", "kind": "api", "metric": "queries", "value": 10.0},
        {"run_id": 1, "scope": "s", "kind": "api", "metric": "http_p50_ms", "value": 20.0},
        {"run_id": 2, "scope": "s", "kind": "api", "metric": "queries", "value": 20.0},
        {"run_id": 2, "scope": "s", "kind": "api", "metric": "http_p50_ms", "value": 90.0},
    ]
    out = d.analyse({"plan": plan, "results": results, "profile": [], "texts": {}}, CFG)
    delta = out["deltas"][0]
    assert delta["timing_baseline_runs"] == []
    assert delta["scopes"]["timings"] == []  # a cold throwaway server is not a timing regression
    assert [r["scope"] for r in delta["scopes"]["queries"]] == ["s"]  # counts still compare
