#!/usr/bin/env python3
"""Advisory SQL detection over the profiles in ``bize_dev`` (PERF-SQLPROF-DETECT, assessment 3c).

Reads what the sweep (``uv run workflow perf sweep``) and the perf test wrote to ``metrics.perf_runs``,
``perf_results``, ``sql_profile`` and ``sql_fingerprints``, and finds:

- **repeat** (N+1 candidate): one statement shape run ``>= repeat.min_per_scope`` times inside one request
  or operation. Shapes that repeat the same number of times are grouped as one loop body, which gives
  "k statements per item x n items" (sales reconcile: 3 per invoice; FIFO: 9 per lot);
- **scaling**: statements per request/operation growing between dataset tiers (fixture -> synthetic-10x,
  per 1k org rows) or between DAG sizes (per unit of the size parameter);
- **slow**: a fingerprint whose p95 (or max, when there are too few samples for a p95) is over a threshold;
- **sql share**: SQL time over ``sql_share.min_share`` of a scope's wall time;
- **regression**: per scope and per fingerprint, the newest run of each partition against the main baseline
  of the same (suite, dataset, cache_state), with the commits in between.

Everything here is a *candidate*, never a defect: a repeat can be a deliberate batch, a slope can be the
right algorithm. Statement counts are compared; timings are reported, never gated. Thresholds come from
the ``detect`` block of ``.agents/perf/budgets.json``. The pure functions take plain dicts so they are
unit-tested without a database; :func:`load` is the only part that reads ``bize_dev`` (read-only) and git.

The report is ``scripts/perf_triage.py --sql`` (one reporter, not two).
"""

from __future__ import annotations

import re
import statistics
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SWEEP_SUITES = ("sweep-pages", "sweep-api", "dag_scale")
BUDGET_SUITE = "perf_budgets"
PARTITION = ("suite", "dataset", "cache_state")
UNSCOPED = "unscoped"

DEFAULTS: dict[str, Any] = {
    "baseline_runs": 20,
    "repeat": {"min_per_scope": 5, "cluster_tolerance": 0.05},
    "scaling": {"min_delta_statements": 5, "min_ratio": 1.5},
    "slow": {"p95_ms": 50.0, "min_samples_for_p95": 20},
    "sql_share": {"min_share": 0.6, "min_wall_ms": 25.0},
    "regression": {"queries_ratio": 1.25, "queries_abs": 2, "timing_report_ratio": 1.5, "timing_min_ms": 5.0},
    "report": {"top_scopes": 15, "top_fingerprints": 15, "top_candidates": 20, "top_deltas": 20},
}

_SIZE_RE = re.compile(r"^(?P<base>[^\[]+)\[(?P<params>[^\]]*)\]$")


def thresholds(budgets: dict[str, Any] | None) -> dict[str, Any]:
    """DEFAULTS overlaid with ``budgets.json``'s ``detect`` block (``_doc`` keys ignored)."""
    cfg: dict[str, Any] = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULTS.items()}
    for key, value in ((budgets or {}).get("detect") or {}).items():
        if key.startswith("_"):
            continue
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key].update({k: v for k, v in value.items() if not k.startswith("_")})
        else:
            cfg[key] = value
    return cfg


def partition_of(run: dict[str, Any]) -> tuple[str, str, str]:
    return tuple(run[k] for k in PARTITION)  # type: ignore[return-value]


def split_scope(scope: str) -> tuple[str, dict[str, float]]:
    """``dag.fifo_consume[executions=10,lots=100]`` -> (``dag.fifo_consume``, {executions: 10, lots: 100})."""
    match = _SIZE_RE.match(scope)
    if not match:
        return scope, {}
    sizes: dict[str, float] = {}
    for part in match["params"].split(","):
        key, _, value = part.partition("=")
        try:
            sizes[key.strip()] = float(value)
        except ValueError:
            return scope, {}
    return match["base"], sizes


def _median(values: list[float]) -> float | None:
    return float(statistics.median(values)) if values else None


# --------------------------------------------------------------------------------------
# Head and baseline
# --------------------------------------------------------------------------------------


def db_server(run: dict[str, Any]) -> str:
    """The DB server class a run measured against (``config.db_server``; older runs used the shared server)."""
    return ((run.get("config") or {}).get("db_server")) or "shared-test-server"


def heads_and_baselines(runs: list[dict[str, Any]], main_eligible, *, baseline_runs: int = 20) -> list[dict[str, Any]]:
    """For each partition: the newest run (head) and up to ``baseline_runs`` earlier main-eligible runs.

    ``main_eligible(run)`` says whether a run may be part of the main baseline: a CI main run, or a local
    sweep of a commit that is on ``origin/main``. A head never sits in its own baseline, and only runs
    older than the head count, so a re-run can't move its own goalposts.
    """
    by_part: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for run in runs:
        by_part[partition_of(run)].append(run)
    out = []
    for part, items in sorted(by_part.items()):
        items.sort(key=lambda r: (r["measured_at"] or "", r["id"]), reverse=True)
        head = items[0]
        base = [r for r in items[1:] if main_eligible(r)][:baseline_runs]
        out.append({"partition": part, "head": head, "baseline": base})
    return out


# --------------------------------------------------------------------------------------
# Signals
# --------------------------------------------------------------------------------------


def repeat_candidates(
    profile: list[dict[str, Any]], texts: dict[str, str], cfg: dict[str, Any]
) -> list[dict[str, Any]]:
    """N+1 candidates in one run's profile rows: repeated shapes, grouped into loop bodies.

    Within a scope, every fingerprint with ``max_per_scope >= min_per_scope`` is a repeat. Repeats whose
    counts are within ``cluster_tolerance`` of each other are one loop body: ``per_item`` statements, run
    ``items`` times. ``loop_statements = items x per_item`` is what batching the loop would save at most.
    """
    rep = cfg["repeat"]
    by_scope: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in profile:
        if row["scope"] == UNSCOPED or row["max_per_scope"] < rep["min_per_scope"]:
            continue
        by_scope[row["scope"]].append(row)
    out = []
    for scope, rows in by_scope.items():
        rows.sort(key=lambda r: (-r["max_per_scope"], r["fingerprint"]))
        groups: list[list[dict[str, Any]]] = []
        for row in rows:
            if groups and row["max_per_scope"] >= groups[-1][0]["max_per_scope"] * (1 - rep["cluster_tolerance"]):
                groups[-1].append(row)
            else:
                groups.append([row])
        for group in groups:
            items = group[0]["max_per_scope"]
            seen = max(max(r["scopes_seen"] for r in group), 1)
            out.append(
                {
                    "run_id": group[0].get("run_id"),
                    "scope": scope,
                    "kind": group[0]["kind"],
                    "items": items,
                    "per_item": len(group),
                    "loop_statements": sum(r["max_per_scope"] for r in group),
                    "sql_ms_per_scope": round(sum(r["total_ms"] for r in group) / seen, 2),
                    "fingerprints": [r["fingerprint"] for r in group],
                    "sample": (texts.get(group[0]["fingerprint"]) or "")[:160],
                    "label": "candidate",
                }
            )
    out.sort(key=lambda c: (-c["loop_statements"], c["scope"]))
    return out


def worst_size_only(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per (operation, loop body size) for sized DAG scopes: the largest size, with the sizes seen."""
    best: dict[tuple, dict[str, Any]] = {}
    for cand in candidates:
        base, sizes = split_scope(cand["scope"])
        key = (base, tuple(sorted(sizes)), cand["per_item"])
        if key not in best or cand["items"] > best[key]["items"]:
            best[key] = {**cand, "base": base}
    return sorted(best.values(), key=lambda c: (-c["loop_statements"], c["scope"]))


def scope_queries(results: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
    """{scope: {metric: value}} for one run's perf_results rows."""
    out: dict[str, dict[str, float]] = defaultdict(dict)
    for row in results:
        out[row["scope"]][row["metric"]] = row["value"]
    return out


def dag_scaling(metrics: dict[str, dict[str, float]], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Statement growth across the sizes of each sized operation (``op[k=v,...]``) in one run.

    Within one family (same op, same size parameters), the smallest and largest sizes are compared; the
    slope is reported per unit of every parameter that changed.
    """
    sc = cfg["scaling"]
    families: dict[tuple, list[tuple[dict[str, float], float]]] = defaultdict(list)
    for scope, m in metrics.items():
        base, sizes = split_scope(scope)
        if sizes and "queries" in m:
            families[(base, tuple(sorted(sizes)))].append((sizes, m["queries"]))
    out = []
    for (base, keys), points in families.items():
        if len(points) < 2:
            continue
        points.sort(key=lambda p: (tuple(p[0][k] for k in keys), p[1]))
        (small, q0), (large, q1) = points[0], points[-1]
        delta = q1 - q0
        ratio = q1 / q0 if q0 else float("inf")
        if delta < sc["min_delta_statements"] or ratio < sc["min_ratio"]:
            continue
        slopes = {k: round(delta / (large[k] - small[k]), 3) for k in keys if large[k] != small[k]}
        out.append(
            {
                "scope": base,
                "family": ",".join(keys),
                "from": {"size": small, "statements": q0},
                "to": {"size": large, "statements": q1},
                "ratio": round(ratio, 2) if q0 else None,
                "slope_per_unit": slopes,
                "label": "candidate",
            }
        )
    out.sort(key=lambda r: -(r["to"]["statements"] - r["from"]["statements"]))
    return out


def dataset_scaling(small: dict[str, Any], large: dict[str, Any], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Statement growth per request between two dataset tiers of the same suite and cache state.

    ``small`` / ``large`` are ``{"run": run, "metrics": scope_queries(...)}``. The slope is per 1,000 org
    rows (sum of ``dataset_rows``; a fixture run with no counts is 0 rows).
    """
    sc = cfg["scaling"]
    rows_small = sum((small["run"].get("dataset_rows") or {}).values())
    rows_large = sum((large["run"].get("dataset_rows") or {}).values())
    span = rows_large - rows_small
    out = []
    for scope, m in large["metrics"].items():
        before = small["metrics"].get(scope, {}).get("queries")
        after = m.get("queries")
        if scope == UNSCOPED or before is None or after is None:
            continue
        delta = after - before
        ratio = after / before if before else float("inf")
        if delta < sc["min_delta_statements"] or ratio < sc["min_ratio"]:
            continue
        out.append(
            {
                "scope": scope,
                "suite": large["run"]["suite"],
                "from": {"dataset": small["run"]["dataset"], "statements": before},
                "to": {"dataset": large["run"]["dataset"], "statements": after},
                "ratio": round(ratio, 2) if before else None,
                "per_1k_rows": round(delta * 1000 / span, 3) if span > 0 else None,
                "label": "candidate",
            }
        )
    out.sort(key=lambda r: -(r["to"]["statements"] - r["from"]["statements"]))
    return out


def slow_fingerprints(
    profile: list[dict[str, Any]], texts: dict[str, str], cfg: dict[str, Any]
) -> list[dict[str, Any]]:
    """Fingerprints whose p95 (max when there are too few samples for a p95) is over ``slow.p95_ms``."""
    limit = float(cfg["slow"]["p95_ms"])
    out = []
    for row in profile:
        if row["scope"] == UNSCOPED:
            continue
        value, basis = (row["p95_ms"], "p95") if row.get("p95_ms") is not None else (row.get("max_ms"), "max")
        if value is None or value < limit:
            continue
        out.append(
            {
                "run_id": row.get("run_id"),
                "scope": row["scope"],
                "fingerprint": row["fingerprint"],
                "ms": round(value, 2),
                "basis": basis,
                "calls": row["calls"],
                "text": (texts.get(row["fingerprint"]) or "")[:160],
                "label": "candidate",
            }
        )
    out.sort(key=lambda r: (-r["ms"], r["scope"]))
    return out


def sql_share(metrics: dict[str, dict[str, float]], cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Scopes whose SQL time is over ``min_share`` of their wall time (p50 of each)."""
    sh = cfg["sql_share"]
    out = []
    for scope, m in metrics.items():
        sql = m.get("sql_p50_ms", m.get("sql_ms"))
        wall = m.get("http_p50_ms", m.get("op_p50_ms"))
        if scope == UNSCOPED or sql is None or not wall or wall < sh["min_wall_ms"]:
            continue
        share = sql / wall
        if share >= sh["min_share"]:
            out.append({"scope": scope, "sql_ms": round(sql, 1), "wall_ms": round(wall, 1), "share": round(share, 2)})
    out.sort(key=lambda r: (-r["sql_ms"], r["scope"]))
    return out


def _over(value: float, median: float, cfg: dict[str, Any]) -> bool:
    reg = cfg["regression"]
    return value > max(median * reg["queries_ratio"], median + reg["queries_abs"])


def scope_regressions(
    head: dict[str, dict[str, float]],
    baseline: list[dict[str, dict[str, float]]],
    cfg: dict[str, Any],
    *,
    timing_baseline: list[dict[str, dict[str, float]]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Per-scope statement-count regressions (the gate's own 25% / +2 rule) and timing deltas (reported only).

    ``head`` and each baseline entry are ``scope_queries`` maps. Returns ``{"queries": [...],
    "improved": [...], "timings": [...], "new_scopes": [...]}``.
    """
    reg = cfg["regression"]
    out: dict[str, list[dict[str, Any]]] = {"queries": [], "improved": [], "timings": [], "new_scopes": []}
    if not baseline:
        return out
    for scope, m in head.items():
        if scope == UNSCOPED:
            continue
        past_q = [b[scope]["queries"] for b in baseline if scope in b and "queries" in b[scope]]
        if not past_q:
            if any(scope in b for b in baseline) or "queries" not in m:
                continue
            out["new_scopes"].append({"scope": scope, "statements": m["queries"]})
            continue
        med = _median(past_q)
        q = m.get("queries")
        if q is not None and _over(q, med, cfg):
            out["queries"].append({"scope": scope, "baseline": med, "head": q, "runs": len(past_q)})
        elif q is not None and med is not None and _over(med, q, cfg):
            out["improved"].append({"scope": scope, "baseline": med, "head": q, "runs": len(past_q)})
        for metric in ("sql_p50_ms", "http_p50_ms", "op_p50_ms", "backend_ms"):
            past = [
                b[scope][metric]
                for b in (baseline if timing_baseline is None else timing_baseline)
                if metric in b.get(scope, {})
            ]
            if metric not in m or not past:
                continue
            base_ms = _median(past)
            now = m[metric]
            if (
                base_ms
                and abs(now - base_ms) >= reg["timing_min_ms"]
                and max(now, base_ms) / min(now, base_ms) >= reg["timing_report_ratio"]
            ):
                out["timings"].append(
                    {"scope": scope, "metric": metric, "baseline": round(base_ms, 1), "head": round(now, 1)}
                )
    for key in ("queries", "improved"):
        out[key].sort(key=lambda r: -abs(r["head"] - r["baseline"]))
    out["timings"].sort(key=lambda r: -abs(r["head"] - r["baseline"]))
    out["new_scopes"].sort(key=lambda r: -r["statements"])
    return out


def fingerprint_regressions(
    head: list[dict[str, Any]], baseline: list[list[dict[str, Any]]], texts: dict[str, str], cfg: dict[str, Any]
) -> dict[str, list[dict[str, Any]]]:
    """Per (scope, fingerprint): more runs of one shape per request than the baseline, or a new shape.

    A *new* shape is one the scope never ran in any baseline run, in a scope the baseline did profile
    (a brand-new scope is not a regression, it is new code). New or worsened repeats are what turn into
    the next N+1.
    """
    out: dict[str, list[dict[str, Any]]] = {"worse": [], "new": []}
    if not baseline:
        return out
    past: dict[tuple[str, str], list[int]] = defaultdict(list)
    scopes_in_base: set[str] = set()
    for run_rows in baseline:
        for row in run_rows:
            past[(row["scope"], row["fingerprint"])].append(row["max_per_scope"])
            scopes_in_base.add(row["scope"])
    for row in head:
        scope, fp = row["scope"], row["fingerprint"]
        if scope == UNSCOPED or scope not in scopes_in_base:
            continue
        hist = past.get((scope, fp))
        entry = {"scope": scope, "fingerprint": fp, "head": row["max_per_scope"], "text": (texts.get(fp) or "")[:160]}
        if not hist:
            out["new"].append({**entry, "baseline": 0})
            continue
        med = _median([float(v) for v in hist])
        if _over(row["max_per_scope"], med, cfg):
            out["worse"].append({**entry, "baseline": med})
    out["worse"].sort(key=lambda r: -(r["head"] - r["baseline"]))
    out["new"].sort(key=lambda r: -r["head"])
    return out


def top_scopes(runs: list[dict[str, Any]], profile: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Scopes ranked by total SQL time x frequency, per dataset.

    *Frequency* is how often the scope ran in the run (``scopes_seen``): in ``sweep-pages`` that is how many
    times one walk through every page fired it, which is the closest thing to real traffic the sweep has.
    ``score = SQL ms per call x frequency`` is the run's total SQL ms for the scope. An endpoint seen in
    ``sweep-pages`` is ranked from that run; ``sweep-api`` (a uniform 5x replay) only adds endpoints no
    page fired; DAG operations count once per operation.
    """
    suite_of = {r["id"]: r["suite"] for r in runs}
    dataset_of = {r["id"]: r["dataset"] for r in runs}
    agg: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in profile:
        if row["scope"] == UNSCOPED or row["run_id"] not in suite_of:
            continue
        key = (dataset_of[row["run_id"]], suite_of[row["run_id"]], row["scope"])
        entry = agg.setdefault(
            key,
            {
                "dataset": key[0],
                "suite": key[1],
                "scope": key[2],
                "kind": row["kind"],
                "seen": 0,
                "sql_ms": 0.0,
                "statements": 0,
            },
        )
        entry["seen"] = max(entry["seen"], row["scopes_seen"])
        entry["sql_ms"] += row["total_ms"]
        entry["statements"] += row["calls"]
    from_pages = {(k[0], k[2]) for k in agg if k[1] == "sweep-pages"}
    rows = []
    for (dataset, suite, scope), e in agg.items():
        if suite == "sweep-api" and (dataset, scope) in from_pages:
            continue
        seen = max(e["seen"], 1)
        if suite == "sweep-api":
            seen = 1  # a replay count is not traffic: rank by one call's cost
        e = {**e, "frequency": seen}
        calls_in_run = max(e["seen"], 1)
        e["sql_ms_per_call"] = round(e["sql_ms"] / calls_in_run, 2)
        e["statements_per_call"] = round(e["statements"] / calls_in_run, 1)
        e["score"] = round(e["sql_ms_per_call"] * seen, 1)
        rows.append(e)
    rows.sort(key=lambda r: (-r["score"], r["scope"]))
    return rows[:limit]


def top_fingerprints(
    profile: list[dict[str, Any]], texts: dict[str, str], runs: list[dict[str, Any]], limit: int
) -> list[dict[str, Any]]:
    """Statement shapes ranked by total SQL ms across the given runs, with the scopes that ran them."""
    dataset_of = {r["id"]: r["dataset"] for r in runs}
    agg: dict[tuple[str, str], dict[str, Any]] = {}
    for row in profile:
        if row["run_id"] not in dataset_of or row["scope"] == UNSCOPED:
            continue
        key = (dataset_of[row["run_id"]], row["fingerprint"])
        e = agg.setdefault(
            key, {"dataset": key[0], "fingerprint": key[1], "calls": 0, "sql_ms": 0.0, "scopes": set(), "p95": None}
        )
        e["calls"] += row["calls"]
        e["sql_ms"] += row["total_ms"]
        e["scopes"].add(row["scope"])
        if row.get("p95_ms") is not None:
            e["p95"] = max(e["p95"] or 0.0, row["p95_ms"])
    rows = []
    for e in agg.values():
        rows.append(
            {
                **e,
                "sql_ms": round(e["sql_ms"], 1),
                "mean_ms": round(e["sql_ms"] / e["calls"], 3) if e["calls"] else None,
                "scopes": sorted(e["scopes"]),
                "text": (texts.get(e["fingerprint"]) or "")[:140],
            }
        )
    rows.sort(key=lambda r: (-r["sql_ms"], r["fingerprint"]))
    return rows[:limit]


def coverage_gaps(api_endpoints: dict[str, str], profiled_scopes: set[str]) -> list[dict[str, str]]:
    """GET API endpoints (``{endpoint: rule}``) no sweep run profiled, i.e. no page fired and no replay ran."""
    return [
        {"endpoint": ep, "rule": rule}
        for ep, rule in sorted(api_endpoints.items(), key=lambda kv: kv[1])
        if ep not in profiled_scopes
    ]


# --------------------------------------------------------------------------------------
# Loading (bize_dev, read-only) and git
# --------------------------------------------------------------------------------------


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30, check=False)


class MainAncestry:
    """``is this commit on origin/main?``, memoised. Unknown commits (not fetched) are not on main."""

    def __init__(self, ref: str = "origin/main") -> None:
        self.ref = ref
        self._cache: dict[str, bool] = {}

    def __call__(self, run: dict[str, Any]) -> bool:
        if run.get("is_main"):
            return True
        sha = run.get("commit_sha") or ""
        if sha not in self._cache:
            self._cache[sha] = bool(sha) and _git("merge-base", "--is-ancestor", sha, self.ref).returncode == 0
        return self._cache[sha]


def commits_between(base: str | None, head: str | None, limit: int = 8) -> list[str]:
    """``git log --oneline`` of ``base..head`` (first-parent, newest first), or [] when either is unknown."""
    if not base or not head or base == head:
        return []
    proc = _git("log", "--oneline", "--first-parent", f"-{limit}", f"{base}..{head}")
    return proc.stdout.strip().splitlines() if proc.returncode == 0 else []


def load(cfg: dict[str, Any], *, main_eligible=None) -> dict[str, Any]:
    """Everything detection needs, from bize_dev. Raises metrics_db.MetricsDBUnavailableError when down."""
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import metrics_db  # noqa: PLC0415

    main_eligible = main_eligible or MainAncestry()
    runs = metrics_db.perf_runs_for([*SWEEP_SUITES, BUDGET_SUITE], per_partition=200)
    plan = heads_and_baselines(runs, main_eligible, baseline_runs=cfg["baseline_runs"])
    run_ids = sorted({r["id"] for p in plan for r in [p["head"], *p["baseline"]]})
    results = metrics_db.perf_results_for(run_ids)
    sweep_ids = [r["id"] for p in plan for r in [p["head"], *p["baseline"]] if r["suite"] != BUDGET_SUITE]
    profile, texts = metrics_db.sql_profile_for(sweep_ids)
    return {"plan": plan, "results": results, "profile": profile, "texts": texts}


def analyse(data: dict[str, Any], cfg: dict[str, Any], *, api_endpoints: dict[str, str] | None = None) -> dict:
    """Run every signal over loaded data. Pure: ``data`` is what :func:`load` returns."""
    results_by_run: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in data["results"]:
        results_by_run[row["run_id"]].append(row)
    profile_by_run: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in data["profile"]:
        profile_by_run[row["run_id"]].append(row)
    texts = data["texts"]
    plan = data["plan"]
    heads = [p["head"] for p in plan if p["head"]["suite"] not in (BUDGET_SUITE, "dag_scale")]
    # The DAG module builds its own orgs, so every dataset's dag_scale run measures the same thing: use the
    # newest one only, or each DAG finding would be listed once per dataset.
    dag_heads = sorted(
        (p["head"] for p in plan if p["head"]["suite"] == "dag_scale"),
        key=lambda r: (r["measured_at"] or "", r["id"]),
    )
    heads += dag_heads[-1:]
    head_profile = [row for h in heads for row in profile_by_run[h["id"]]]
    rpt = cfg["report"]

    candidates = []
    slow = []
    for head in heads:
        candidates += repeat_candidates(profile_by_run[head["id"]], texts, cfg)
        slow += slow_fingerprints(profile_by_run[head["id"]], texts, cfg)
    run_of = {h["id"]: h for h in heads}
    for c in candidates:
        c["dataset"] = run_of[c["run_id"]]["dataset"]
        c["suite"] = run_of[c["run_id"]]["suite"]
    for s in slow:
        s["dataset"] = run_of[s["run_id"]]["dataset"]

    scaling: list[dict[str, Any]] = []
    shares: list[dict[str, Any]] = []
    for head in heads:
        metrics = scope_queries(results_by_run[head["id"]])
        if head["suite"] == "dag_scale":
            scaling += [{**r, "dataset": head["dataset"], "suite": head["suite"]} for r in dag_scaling(metrics, cfg)]
        shares += [{**r, "dataset": head["dataset"], "suite": head["suite"]} for r in sql_share(metrics, cfg)]
    # Dataset tiers: same suite and cache state, smallest dataset (by org rows) against each larger one.
    by_suite: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for head in heads:
        if head["suite"] != "dag_scale":
            by_suite[(head["suite"], head["cache_state"])].append(head)
    reported: set[tuple[str, str]] = set()
    for _key, tiers in sorted(by_suite.items(), key=lambda kv: kv[0][0] != "sweep-pages"):
        tiers.sort(key=lambda r: sum((r.get("dataset_rows") or {}).values()))
        for larger in tiers[1:]:
            # sweep-pages first: an endpoint it already showed isn't repeated from the sweep-api replay.
            for row in dataset_scaling(
                {"run": tiers[0], "metrics": scope_queries(results_by_run[tiers[0]["id"]])},
                {"run": larger, "metrics": scope_queries(results_by_run[larger["id"]])},
                cfg,
            ):
                if (row["scope"], larger["dataset"]) not in reported:
                    reported.add((row["scope"], larger["dataset"]))
                    scaling.append(row)

    deltas = []
    for p in plan:
        head, base = p["head"], p["baseline"]
        entry: dict[str, Any] = {
            "partition": dict(zip(PARTITION, p["partition"], strict=True)),
            "head": {k: head[k] for k in ("id", "commit_sha", "branch", "measured_at", "is_main")},
            "baseline_runs": [b["id"] for b in base],
            "baseline_commit": base[0]["commit_sha"] if base else None,
        }
        # Timings only against runs on the same kind of DB server (a throwaway pg_stat_statements container is
        # cold and slower): statement counts don't depend on it, so they use the whole baseline.
        same_server = [b for b in base if db_server(b) == db_server(head)]
        entry["timing_baseline_runs"] = [b["id"] for b in same_server]
        entry["db_server"] = db_server(head)
        entry["scopes"] = scope_regressions(
            scope_queries(results_by_run[head["id"]]),
            [scope_queries(results_by_run[b["id"]]) for b in base],
            cfg,
            timing_baseline=[scope_queries(results_by_run[b["id"]]) for b in same_server],
        )
        if head["suite"] != BUDGET_SUITE:
            entry["fingerprints"] = fingerprint_regressions(
                profile_by_run[head["id"]], [profile_by_run[b["id"]] for b in base], texts, cfg
            )
        deltas.append(entry)

    profiled = {
        row["scope"] for h in heads if h["suite"] in ("sweep-pages", "sweep-api") for row in profile_by_run[h["id"]]
    }
    profiled |= {
        row["scope"] for h in heads if h["suite"] in ("sweep-pages", "sweep-api") for row in results_by_run[h["id"]]
    }
    return {
        "heads": [
            {k: h[k] for k in ("id", "suite", "dataset", "cache_state", "commit_sha", "measured_at")} for h in heads
        ],
        "top_scopes": top_scopes(heads, head_profile, rpt["top_scopes"] * 2),
        "top_fingerprints": top_fingerprints(head_profile, texts, heads, rpt["top_fingerprints"] * 2),
        "candidates": worst_size_only(candidates),
        "scaling": scaling,
        "slow": slow,
        "sql_share": shares,
        "deltas": deltas,
        "coverage_gaps": coverage_gaps(api_endpoints, profiled) if api_endpoints is not None else None,
    }
