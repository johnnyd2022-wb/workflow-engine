#!/usr/bin/env python3
"""Deterministic performance triage: fuse the static perf-rule findings, the app's route
surface, the perf budgets, and the last measured run into one priority-ordered checklist.

Owned by the perf-guardrails skill. Answers, in one cheap pass, the question an agent
would otherwise re-derive by reading the whole app: which routes are most likely slow
(static semgrep evidence), which of those are actually measured against budgets, and
which measured ones are over. Skills run this BEFORE spending tokens on manual perf
archaeology, and rerun it after a page/flow changes so the checklist stays current.

Design rules (same as preflight.py / e2e_coverage.py / error_scan.py):
- stdlib only, except importing the app's url_map via scripts/e2e_coverage.py (the only
  accurate source of the route surface) and shelling out to semgrep if it is on PATH.
- machine-readable first (`--json`); humans get the summary; `--markdown` renders the checklist on stdout.
- it reports and ranks; fixing a finding is the calling skill's decision.
- an absent tool degrades honestly: no semgrep means `static: unavailable` in the
  output, never a silently empty finding list.

Inputs:
- .semgrep/rules/performance.yml     via `semgrep --json` (static N+1 / unbounded-query rules)
- app.url_map                        via scripts/e2e_coverage.py (routes + exclusions)
- .agents/perf/budgets.json          what is measured, and against what
- the `bize_dev` metrics DB   what the last perf-test run actually observed (metrics_db.latest_perf_run)

SQL detection (PERF-SQLPROF-DETECT, `--sql`): the sweep's profiles in `bize_dev` (sql_profile,
sql_fingerprints, perf_results) go through scripts/sql_detect.py, which adds the report sections:
top scopes by SQL time x frequency, top fingerprints, N+1 candidates, scaling, slow statements and
SQL share, baseline deltas with commits, and coverage gaps. Thresholds are the `detect` block of
budgets.json. Every SQL finding is a *candidate* and advisory: `--check` never fails on one.

Usage:
    python scripts/perf_triage.py                 # human summary + checklist
    python scripts/perf_triage.py --sql --markdown   # checklist plus the SQL detection sections
    python scripts/perf_triage.py --sql --write-report   # write .agents/reports/perf/sql-detect-<date>.md
    python scripts/perf_triage.py --json          # full machine-readable output
    python scripts/perf_triage.py --markdown      # print the checklist as Markdown
    python scripts/perf_triage.py --check         # exit 1 on ceiling breach or an
                                                  #   unmeasured area with WARNING findings
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import subprocess
import sys
from contextlib import redirect_stdout
from datetime import UTC, date, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BUDGETS_FILE = REPO_ROOT / ".agents" / "perf" / "budgets.json"
PERF_RULES = REPO_ROOT / ".semgrep" / "rules" / "performance.yml"
REPORT_DIR = REPO_ROOT / ".agents" / "reports" / "perf"

SEVERITY_WEIGHT = {"ERROR": 5, "WARNING": 3, "INFO": 1}

# File location -> feature area -> route prefixes. Attribution is honest at AREA
# granularity: a finding in app/core/backend/backend.py cannot be pinned to one route
# without call-graph analysis, but it raises the priority of every route its area serves.
AREA_ROUTE_PREFIXES: dict[str, tuple[str, ...]] = {
    "crm": ("/crm", "/api/crm"),
    "workflow_engine": ("/workflow-engine",),
    # Match the specific route owner before the wider Core and Inventory prefixes.
    "traceability": ("/core/sourcemap", "/api/core/sourcemap", "/api/core/inventory/trace"),
    "wastage": ("/core/inventory/dispose", "/api/core/inventory/wastage"),
    "reconciliation": ("/api/core/inventory/reconcile",),
    "execution": (
        "/core/executions",
        "/core/record",
        "/core/flows/batches",
        "/core/flows/executions",
        "/api/core/executions",
        "/api/core/execution-metadata",
        "/api/core/evidence",
    ),
    "process_design": ("/core/processes", "/core/flows", "/api/core/processes", "/api/core/process-docs"),
    "inventory": (
        "/core/inventory",
        "/core/stocktake",
        "/core/suppliers",
        "/api/core/inventory",
        "/api/core/stocktake",
        "/api/core/suppliers",
        "/api/core/config/units",
    ),
    "core": ("/core", "/api/core", "/auth", "/org", "/dashboard"),
    "shared-frontend": (),  # app/ui — served into every page; findings score globally
}


def area_of_file(path: str) -> str:
    if path.startswith("app/features/"):
        parts = path.split("/")
        return parts[2] if len(parts) > 2 else "core"
    if path.startswith("app/ui/"):
        return "shared-frontend"
    return "core"


def area_of_route(rule: str) -> str:
    for area, prefixes in AREA_ROUTE_PREFIXES.items():
        if any(rule == p or rule.startswith(p + "/") or rule.startswith(p) and p != "/" for p in prefixes):
            return area
    return "core"


# --------------------------------------------------------------------------------------
# Inputs
# --------------------------------------------------------------------------------------


def static_findings() -> dict:
    """Run the repo's performance semgrep rules over app/. Degrades honestly."""
    if not PERF_RULES.exists():
        return {"status": "unavailable", "reason": f"{PERF_RULES} missing", "findings": []}
    if shutil.which("semgrep") is None:
        return {"status": "unavailable", "reason": "semgrep not on PATH", "findings": []}
    proc = subprocess.run(
        [
            "semgrep",
            "--config",
            str(PERF_RULES),
            "--json",
            "--quiet",
            # vendored third-party bundles are not ours to fix; findings there are noise
            "--exclude",
            "*.full.js",
            "--exclude",
            "*.iife.js",
            "app/",
        ],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=300,
    )
    try:
        raw = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"status": "unavailable", "reason": f"semgrep failed rc={proc.returncode}", "findings": []}
    # rc=2 with parseable output means some RULES failed to parse: report degraded, keep
    # the findings that did run rather than pretending the scan was clean or empty.
    rule_errors = [e.get("rule_id", "?") for e in raw.get("errors", []) if e.get("type") == "Rule parse error"]
    status = "ok" if not rule_errors else f"degraded ({len(rule_errors)} broken rules: {', '.join(rule_errors)})"
    findings = [
        {
            "file": str(Path(r["path"]).as_posix()),
            "line": r["start"]["line"],
            "rule": r["check_id"].rsplit(".", 1)[-1],
            "severity": r["extra"]["severity"],
            "area": area_of_file(str(Path(r["path"]).as_posix())),
        }
        for r in raw.get("results", [])
    ]
    return {"status": status, "findings": findings}


def route_surface() -> list[dict]:
    """Non-excluded (rule, methods) pairs, reusing e2e_coverage's app import + exclusions."""
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    sys.path.insert(0, str(REPO_ROOT))
    import e2e_coverage  # noqa: PLC0415

    return [r for r in e2e_coverage.app_routes() if not e2e_coverage._excluded(r["rule"])]


def load_last_run() -> dict | None:
    """The most recent perf run from the metrics DB; None if there is none or the DB is down
    (the triage then falls back to static findings only, as it did with no last-run.json)."""
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import metrics_db  # noqa: PLC0415

    try:
        return metrics_db.latest_perf_run()
    except metrics_db.MetricsDBUnavailableError:
        return None


def load_json(path: Path) -> dict | None:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------------------
# Triage
# --------------------------------------------------------------------------------------


def load_sql(budgets: dict, routes: list[dict]) -> dict:
    """SQL detection over bize_dev's profiles; ``{"status": "unavailable", ...}`` when the DB is down."""
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    import sql_detect  # noqa: PLC0415

    import metrics_db  # noqa: PLC0415

    cfg = sql_detect.thresholds(budgets)
    api = {r["endpoint"]: r["rule"] for r in routes if r["rule"].startswith("/api/") and "GET" in r.get("methods", [])}
    try:
        data = sql_detect.load(cfg)
    except metrics_db.MetricsDBUnavailableError as exc:
        return {"status": "unavailable", "reason": str(exc), "thresholds": cfg}
    out = sql_detect.analyse(data, cfg, api_endpoints=api)
    for delta in out["deltas"]:
        delta["commits"] = sql_detect.commits_between(delta["baseline_commit"], delta["head"]["commit_sha"])
    return {"status": "ok", "thresholds": cfg, **out}


def sql_checklist_items(sql: dict) -> list[dict]:
    """N+1 and scaling candidates as checklist rows: measured, so above static suspicion, below budget breaches."""
    items = []
    for c in sql.get("candidates", [])[:10]:
        if c["items"] < 10:
            continue
        items.append(
            {
                "priority": 30 + min(19, int(math.log2(max(c["loop_statements"], 1)))),
                "kind": "n+1-candidate",
                "route": f"{c['scope']} ({c['dataset']})",
                "evidence": f"{c['per_item']} statement(s) x {c['items']} items = {c['loop_statements']} in one "
                f"{'request' if c['kind'] in ('api', 'page') else 'operation'}",
                "action": "candidate, not a defect: check whether the loop can batch (IN (...), selectinload, one join)",
            }
        )
    return items


def build_triage(*, sql: bool = False) -> dict:
    static = static_findings()
    budgets = load_json(BUDGETS_FILE) or {}
    last_run = load_last_run()
    routes = route_surface()

    # measure.api entries are normally a bare route string (GET); a route that needs a
    # request body to be measured meaningfully uses the object form {route, method, body}
    # instead (see budgets.json's _doc and test_perf_budgets.py._api_entries) — pull the
    # route string out of either shape.
    api_routes = {
        item if isinstance(item, str) else item["route"] for item in budgets.get("measure", {}).get("api", [])
    }
    measured = set(budgets.get("measure", {}).get("pages", [])) | api_routes

    area_score: dict[str, int] = {}
    area_files: dict[str, dict[str, int]] = {}
    for f in static["findings"]:
        w = SEVERITY_WEIGHT.get(f["severity"], 1)
        area_score[f["area"]] = area_score.get(f["area"], 0) + w
        area_files.setdefault(f["area"], {})
        area_files[f["area"]][f["file"]] = area_files[f["area"]].get(f["file"], 0) + w
    global_score = area_score.pop("shared-frontend", 0)

    results_by_route = {r["route"]: r for r in (last_run or {}).get("results", [])}

    items: list[dict] = []

    # 1. Measured breaches — real observed evidence outranks static suspicion.
    for route, res in results_by_route.items():
        if res.get("over_ceiling"):
            items.append(
                {
                    "priority": 100,
                    "kind": "ceiling-breach",
                    "route": route,
                    "evidence": "; ".join(res["over_ceiling"]),
                    "action": "regression — bisect the change and fix before anything else ships",
                }
            )
        elif res.get("over_budget"):
            items.append(
                {
                    "priority": 50 + area_score.get(area_of_route(route), 0),
                    "kind": "budget-breach",
                    "route": route,
                    "evidence": "; ".join(res["over_budget"]),
                    "action": "investigate; likely candidates are this area's static findings below",
                }
            )

    # 2. Static findings, heaviest files first — the "likely worst performance" queue.
    for area, files in sorted(area_files.items(), key=lambda kv: -sum(kv[1].values())):
        for file, score in sorted(files.items(), key=lambda kv: -kv[1]):
            lines = sorted(
                f"{f['rule']}:{f['line']}({f['severity'][0]})" for f in static["findings"] if f["file"] == file
            )
            items.append(
                {
                    "priority": 10 + score,
                    "kind": "static-finding",
                    "route": f"[{area}] {file}",
                    "evidence": ", ".join(lines),
                    "action": "fix the pattern or justify with a scoped `# nosemgrep` + reason",
                }
            )

    # 3. Areas with WARNING+ static findings but no measured route: blind spots.
    unmeasured_hot = []
    for area, score in area_score.items():
        area_routes = [r["rule"] for r in routes if area_of_route(r["rule"]) == area]
        if score >= SEVERITY_WEIGHT["WARNING"] and not any(r in measured for r in area_routes):
            unmeasured_hot.append(area)
            items.append(
                {
                    "priority": 10 + score,
                    "kind": "unmeasured-area",
                    "route": f"[{area}]",
                    "evidence": f"static score {score}, no route in .agents/perf/budgets.json measure lists",
                    "action": "add this area's key page + API routes to the measure lists",
                }
            )

    sql_data = load_sql(budgets, routes) if sql else None
    if sql_data and sql_data["status"] == "ok":
        items += sql_checklist_items(sql_data)

    items.sort(key=lambda i: -i["priority"])

    ceiling_breaches = [i for i in items if i["kind"] == "ceiling-breach"]
    return {
        "generated": datetime.now(UTC).isoformat(timespec="seconds"),
        "static": {"status": static["status"], **({"reason": static["reason"]} if "reason" in static else {})},
        "summary": {
            "routes_considered": len(routes),
            "routes_measured": len(measured),
            "static_findings": len(static["findings"]),
            "global_shared_frontend_score": global_score,
            "last_run": (last_run or {}).get("generated"),
            "ceiling_breaches": len(ceiling_breaches),
            "budget_breaches": len([i for i in items if i["kind"] == "budget-breach"]),
            "unmeasured_hot_areas": unmeasured_hot,
        },
        "checklist": items,
        **({"sql": sql_data} if sql_data is not None else {}),
    }


# --------------------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------------------


def render_human(data: dict) -> str:
    s = data["summary"]
    out = ["perf triage"]
    out.append(
        f"  routes: {s['routes_considered']} considered, {s['routes_measured']} measured; "
        f"static: {data['static']['status']} ({s['static_findings']} findings); "
        f"last run: {s['last_run'] or 'none'}"
    )
    out.append(
        f"  breaches: {s['ceiling_breaches']} ceiling (blocking), {s['budget_breaches']} budget (advisory); "
        f"unmeasured hot areas: {', '.join(s['unmeasured_hot_areas']) or 'none'}"
    )
    if data["checklist"]:
        out.append("\n  checklist (highest priority first):")
        for i, item in enumerate(data["checklist"], 1):
            out.append(f"    {i:2}. [{item['priority']:3}] {item['kind']:15} {item['route']}")
            out.append(f"         {item['evidence']}")
            out.append(f"         → {item['action']}")
    else:
        out.append("  ✓ nothing to triage")
    return "\n".join(out)


def render_index(data: dict) -> str:
    s = data["summary"]
    lines = [
        "# Performance priority checklist — GENERATED",
        "",
        f"Generated {data['generated']} from the metrics database and current Semgrep scan.",
        "",
        f"- static rules: **{data['static']['status']}** ({s['static_findings']} findings, "
        f"shared-frontend score {s['global_shared_frontend_score']})",
        f"- routes measured: **{s['routes_measured']}** of {s['routes_considered']} considered",
        f"- last measured run: {s['last_run'] or 'none'}",
        f"- breaches: **{s['ceiling_breaches']} ceiling (blocking)**, {s['budget_breaches']} budget (advisory)",
        "",
        "| # | priority | kind | where | evidence | action |",
        "|---|---|---|---|---|---|",
    ]
    for i, item in enumerate(data["checklist"], 1):
        lines.append(
            f"| {i} | {item['priority']} | {item['kind']} | `{item['route']}` | {item['evidence']} | {item['action']} |"
        )
    if not data["checklist"]:
        lines.append("| – | – | – | – | nothing to triage | – |")
    lines.append("")
    return "\n".join(lines)


def _md(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _size(sizes: dict) -> str:
    return ",".join(f"{k}={v:g}" for k, v in sizes.items())


def render_sql(sql: dict) -> str:
    """The SQL detection sections (assessment 3c). Advisory: every finding is a candidate."""
    if sql.get("status") != "ok":
        return f"## SQL detection\n\nunavailable: {sql.get('reason', '?')} (no bize_dev; nothing was analysed)\n"
    cfg = sql["thresholds"]
    rpt = cfg["report"]
    lines: list[str] = []
    w = lines.append
    w("## SQL detection (advisory)")
    w("")
    w(
        "From the newest run of each (suite, dataset, cache_state) in `bize_dev`. Every finding is a **candidate**, "
        "not a defect: a repeat can be a deliberate batch and a slope can be the right algorithm. Statement counts "
        "are compared; timings are reported, never gated. Thresholds: `budgets.json` `detect` "
        f"(repeat >= {cfg['repeat']['min_per_scope']} per scope; scaling >= +{cfg['scaling']['min_delta_statements']} "
        f"statements and x{cfg['scaling']['min_ratio']}; slow p95 >= {cfg['slow']['p95_ms']} ms; SQL share >= "
        f"{cfg['sql_share']['min_share']:.0%} of >= {cfg['sql_share']['min_wall_ms']} ms; regression > "
        f"max(x{cfg['regression']['queries_ratio']}, +{cfg['regression']['queries_abs']}) of the main median)."
    )
    w("")
    w("| Suite | Dataset | Cache | Run | Commit | Measured |")
    w("|---|---|---|---|---|---|")
    for h in sql["heads"]:
        w(
            f"| {h['suite']} | {h['dataset']} | {h['cache_state']} | {h['id']} | `{(h['commit_sha'] or '?')[:10]}` | "
            f"{(h['measured_at'] or '')[:16]} |"
        )
    w("")

    w("### Top scopes by SQL time x frequency")
    w("")
    w(
        "*Frequency* is how often the scope ran in its run: for `sweep-pages`, how many times one walk through every "
        "page fired it. Endpoints no page fired are ranked from the `sweep-api` replay at frequency 1; DAG "
        "operations count once per run at each size. Score = SQL ms per call x frequency."
    )
    w("")
    for title, kinds in (("Requests (pages and APIs)", ("api", "page")), ("DAG and other operations", ("dag", "op"))):
        rows = [r for r in sql["top_scopes"] if r["kind"] in kinds][: rpt["top_scopes"]]
        w(f"**{title}**")
        w("")
        w("| Score | Scope | Dataset | Suite | Frequency | Statements / call | SQL ms / call |")
        w("|---|---|---|---|---|---|---|")
        for r in rows:
            w(
                f"| {r['score']:.0f} | `{r['scope']}` | {r['dataset']} | {r['suite']} | {r['frequency']} | "
                f"{r['statements_per_call']:g} | {r['sql_ms_per_call']:.1f} |"
            )
        w("")

    w("### Top fingerprints")
    w("")
    w("| SQL ms | Calls | Mean ms | Max p95 ms | Dataset | Scopes | Statement (truncated) |")
    w("|---|---|---|---|---|---|---|")
    for r in sql["top_fingerprints"][: rpt["top_fingerprints"]]:
        scopes = ", ".join(f"`{s}`" for s in r["scopes"][:3]) + (
            f" +{len(r['scopes']) - 3}" if len(r["scopes"]) > 3 else ""
        )
        p95 = f"{r['p95']:.1f}" if r["p95"] is not None else "–"
        w(
            f"| {r['sql_ms']:.0f} | {r['calls']} | {r['mean_ms']:.2f} | {p95} | {r['dataset']} | {scopes} | "
            f"`{_md(r['text'])}` |"
        )
    w("")

    w("### N+1 candidates (repeated statements inside one request or operation)")
    w("")
    w(
        "Statements that repeat the same number of times in one scope are grouped as one loop body: *k per item x n "
        "items*. *Loop statements* is the most batching could save. Sized DAG operations show their largest size."
    )
    w("")
    w("| Loop statements | Per item x items | Scope | Dataset | SQL ms / scope | First statement (truncated) |")
    w("|---|---|---|---|---|---|")
    for c in sql["candidates"][: rpt["top_candidates"]]:
        w(
            f"| {c['loop_statements']} | {c['per_item']} x {c['items']} | `{c['scope']}` | {c['dataset']} | "
            f"{c['sql_ms_per_scope']:.1f} | `{_md(c['sample'])}` |"
        )
    w("")

    w("### Scaling candidates (statements grow with data or graph size)")
    w("")
    w("| Scope | Suite | From | To | Growth | Slope |")
    w("|---|---|---|---|---|---|")
    for r in sql["scaling"]:
        if "family" in r:
            src = f"{_size(r['from']['size'])}: {r['from']['statements']:g}"
            dst = f"{_size(r['to']['size'])}: {r['to']['statements']:g}"
            slope = ", ".join(f"{v:g} per {k}" for k, v in r["slope_per_unit"].items())
        else:
            src = f"{r['from']['dataset']}: {r['from']['statements']:g}"
            dst = f"{r['to']['dataset']}: {r['to']['statements']:g}"
            slope = f"{r['per_1k_rows']:g} per 1k org rows" if r["per_1k_rows"] is not None else "–"
        growth = f"x{r['ratio']:g}" if r["ratio"] is not None else "from 0"
        w(f"| `{r['scope']}` | {r['suite']} | {src} | {dst} | {growth} | {slope} |")
    if not sql["scaling"]:
        w("| – | – | – | – | – | nothing over the thresholds |")
    w("")

    w("### Slow statements and SQL-bound scopes")
    w("")
    w(
        "Laptop timings with no network between app and DB: a relative signal. *max* means fewer than "
        f"{cfg['slow']['min_samples_for_p95']} samples, so no p95 was stored."
    )
    w("")
    w("| ms | Basis | Calls | Scope | Dataset | Statement (truncated) |")
    w("|---|---|---|---|---|---|")
    for r in sql["slow"][: rpt["top_fingerprints"]]:
        w(f"| {r['ms']:.1f} | {r['basis']} | {r['calls']} | `{r['scope']}` | {r['dataset']} | `{_md(r['text'])}` |")
    if not sql["slow"]:
        w("| – | – | – | – | – | nothing over the threshold |")
    w("")
    w("| SQL share | SQL ms p50 | Wall ms p50 | Scope | Dataset |")
    w("|---|---|---|---|---|")
    for r in sql["sql_share"][: rpt["top_fingerprints"]]:
        w(f"| {r['share']:.0%} | {r['sql_ms']:.1f} | {r['wall_ms']:.1f} | `{r['scope']}` | {r['dataset']} |")
    if not sql["sql_share"]:
        w("| – | – | – | nothing over the threshold | – |")
    w("")

    w("### Baseline deltas, with commits")
    w("")
    w(
        "Each partition's newest run against the median of up to "
        f"{cfg['baseline_runs']} earlier main runs of the same (suite, dataset, cache_state): CI main runs, or "
        "local sweeps of a commit on `origin/main`. Statement-count rule = the `mr_perf` gate's (25% / +2); here it "
        "only reports. Timing deltas are listed when they moved by "
        f"x{cfg['regression']['timing_report_ratio']} and {cfg['regression']['timing_min_ms']} ms, never gated."
    )
    w("")
    for d in sql["deltas"]:
        part = d["partition"]
        head = d["head"]
        title = f"#### {part['suite']} / {part['dataset']} / {part['cache_state']}: run {head['id']} `{(head['commit_sha'] or '?')[:10]}`"
        w(title)
        w("")
        if not d["baseline_runs"]:
            w("No earlier main run in this partition yet: nothing to compare (this run starts the baseline).")
            w("")
            continue
        w(
            f"Baseline: {len(d['baseline_runs'])} run(s), newest at `{(d['baseline_commit'] or '?')[:10]}`. "
            + (
                "Same commit as the head: deltas are run-to-run noise."
                if d["baseline_commit"] == head["commit_sha"]
                else ""
            )
        )
        if d.get("timing_baseline_runs") is not None and len(d["timing_baseline_runs"]) < len(d["baseline_runs"]):
            w(
                f"Timings compared with {len(d['timing_baseline_runs'])} of those runs only: the head ran on "
                f"`{d['db_server']}`, and timings are compared only on the same kind of DB server."
            )
        if d.get("commits"):
            w("")
            w("Commits since the newest baseline run (first parent, newest first):")
            w("")
            for line in d["commits"]:
                w(f"- `{_md(line)}`")
        w("")
        sc = d["scopes"]
        fps = d.get("fingerprints", {"worse": [], "new": []})
        if not any([sc["queries"], sc["improved"], sc["timings"], sc["new_scopes"], fps["worse"], fps["new"]]):
            w("No statement-count change over the rule and no timing move worth listing.")
            w("")
            continue
        w("| Change | Scope | Baseline | Head | Detail |")
        w("|---|---|---|---|---|")
        top = rpt["top_deltas"]
        for r in sc["queries"][:top]:
            w(f"| more statements | `{r['scope']}` | {r['baseline']:g} | {r['head']:g} | median of {r['runs']} runs |")
        for r in fps["worse"][:top]:
            w(f"| repeat grew | `{r['scope']}` | {r['baseline']:g} | {r['head']} | `{_md(r['text'][:90])}` |")
        for r in fps["new"][:top]:
            if r["head"] >= cfg["repeat"]["min_per_scope"]:
                w(f"| new repeated statement | `{r['scope']}` | 0 | {r['head']} | `{_md(r['text'][:90])}` |")
        for r in sc["new_scopes"][:8]:
            w(f"| new scope | `{r['scope']}` | – | {r['statements']:g} | not in the baseline runs |")
        if len(sc["new_scopes"]) > 8:
            w(f"| new scope | {len(sc['new_scopes']) - 8} more | – | – | fewer statements than the ones above |")
        for r in sc["improved"][:top]:
            w(f"| fewer statements | `{r['scope']}` | {r['baseline']:g} | {r['head']:g} | median of {r['runs']} runs |")
        for r in sc["timings"][:top]:
            w(f"| timing (reported) | `{r['scope']}` | {r['baseline']:g} | {r['head']:g} | {r['metric']} |")
        new_quiet = [r for r in fps["new"] if r["head"] < cfg["repeat"]["min_per_scope"]]
        if new_quiet:
            w(
                f"| new statements | {len(new_quiet)} shape(s) | – | – | in scopes the baseline profiled, each run < {cfg['repeat']['min_per_scope']}x |"
            )
        w("")

    gaps = sql.get("coverage_gaps")
    w("### Coverage gaps")
    w("")
    if gaps is None:
        w("Route surface unavailable: coverage gaps not computed.")
    else:
        w(
            f"{len(gaps)} GET `/api` endpoints in `app.url_map` that no sweep run profiled: no page fired them and the "
            "replay only re-sends what pages fired. Most take an id in the path, so a page has to open a record first. "
            "The page-by-page inventory is in the day's `sql-sweep-<date>.md`."
        )
        w("")
        by_area: dict[str, list[str]] = {}
        for g in gaps:
            parts = g["rule"].split("/")
            prefix = "/".join(parts[:4] if parts[2] == "core" and len(parts) > 4 else parts[:3])
            by_area.setdefault(prefix, []).append(g["rule"])
        w("| Prefix | Unprofiled GET endpoints | Examples |")
        w("|---|---|---|")
        for area, rules in sorted(by_area.items(), key=lambda kv: -len(kv[1])):
            w(f"| {area} | {len(rules)} | {', '.join(f'`{r}`' for r in rules[:4])} |")
    w("")
    return "\n".join(lines)


def write_report(data: dict, day: str) -> Path:
    path = REPORT_DIR / f"sql-detect-{day}.md"
    head = [
        f"# SQL detection {day} (PERF-SQLPROF-DETECT)",
        "",
        "Generated by `uv run python scripts/perf_triage.py --sql --write-report` (the sweep runs it at the end) from "
        "`bize_dev`: do not edit by hand, re-run it. Design: assessment section 3c "
        "(`.agents/reports/perf/sql-profiling-assessment.md`).",
        "",
        "",
    ]
    path.write_text("\n".join(head) + render_sql(data.get("sql", {})) + "\n" + render_index(data))
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic performance triage checklist.")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--markdown", action="store_true", help="print the checklist as Markdown")
    parser.add_argument("--sql", action="store_true", help="add the SQL detection sections (reads bize_dev)")
    parser.add_argument(
        "--write-report",
        action="store_true",
        help="write .agents/reports/perf/sql-detect-<date>.md (implies --sql)",
    )
    parser.add_argument("--date", default=date.today().isoformat(), help="report date for --write-report")
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 on any ceiling breach or unmeasured area with WARNING-level findings",
    )
    args = parser.parse_args()

    try:
        with redirect_stdout(sys.stderr):
            data = build_triage(sql=True) if (args.sql or args.write_report) else build_triage()
    except Exception as exc:  # pragma: no cover - defensive
        msg = {"error": f"could not build triage: {exc}"}
        print(json.dumps(msg) if args.json else f"perf_triage: {msg['error']}", file=sys.stderr)
        return 2

    if args.write_report:
        print(f"wrote {write_report(data, args.date).relative_to(REPO_ROOT)}")
    elif args.json:
        print(json.dumps(data, indent=2, default=str))
    elif args.markdown:
        if "sql" in data:
            print(render_sql(data["sql"]))
        print(render_index(data))
    else:
        print(render_human(data))

    if args.check and (data["summary"]["ceiling_breaches"] or data["summary"]["unmeasured_hot_areas"]):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
