#!/usr/bin/env python3
"""One SQL profiling sweep: private DB, seed, run, flush to bize_dev, report (PERF-SQLPROF-SWEEP).

    uv run workflow perf sweep [--dataset fixture|10x] [--suite pages,api,dag]
    env -u ENVIRONMENT uv run python scripts/sql_sweep.py --dataset 10x --suite dag

Spec: .agents/specs/sql-sweep.md. Design: assessment section 3b. What it does, in order:

1. Creates the private database ``workflow-engine-test_<worker>`` (default worker ``sqlsweep_<hash of this
   checkout>``, so sweeps from two worktrees never share a DB), dropping an earlier copy only if a sweep made it
   and nobody is connected to it, and runs ``alembic upgrade head`` on it. The shared ``workflow-engine-test`` is never touched:
   every child process gets ``PYTEST_XDIST_WORKER=<worker>``, which config_loader appends to the DB name.
2. Runs the suites with the profiler in ``full`` mode and be-cache forced off (``BIZE_CACHE_ENABLED=0``), so
   every number is Postgres-backed and runs compare like with like:
   - ``pages``: tests/e2e/test_page_load_audit.py in sweep mode (tests/e2e/sql_sweep.py);
   - ``api``: the last test of that module, replaying every GET the pages fired (needs ``pages``);
   - ``dag``: tests/test_sql_sweep_dag.py (``--dag-sizes full`` adds the slow sizes).
3. Writes one ``metrics.perf_runs`` row per suite to bize_dev through ``metrics_db.record_sql_profile`` with
   the run context (suite, dataset, dataset_rows, cache_state, db_transport, config). Inserts only.
4. Writes the coverage inventory ``.agents/reports/perf/sql-sweep-<date>.md`` from every dataset run that day
   (raw results stay in ``.agents/tmp/sql-sweep/<date>/<dataset>/``, gitignored) and prints a summary.
5. Drops the private database unless ``--keep-db``.

``--pgss`` (PERF-SQLPROF-DETECT) runs all of the above on a throwaway ``postgres:16`` container with
``pg_stat_statements`` preloaded instead of the shared server (scripts/sql_pgss.py), snapshots the extension
before and after each pytest run, and puts the per-``queryid`` diff in the raw results and the report. The
container is removed at the end (kept with ``--keep-db``). The shared ``:8401`` server is never restarted.

Limits: one client, one thread at a time, in-process werkzeug server, no network between app and DB, warm
Postgres buffers. It tells you which requests and operations run the most SQL; it is not production latency.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
from datetime import date
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

# One private DB per checkout: two agents sweeping from two worktrees must not drop each other's DB.
DEFAULT_WORKER = f"sqlsweep_{hashlib.sha1(str(REPO_ROOT).encode()).hexdigest()[:8]}"  # noqa: S324 -- a name, not security
# The DB comment that marks a private DB as the sweep's own, so it never drops a branch's or pytest's DB.
SWEEP_DB_MARK = "sql-sweep private DB (scripts/sql_sweep.py)"
SUITES = ("pages", "api", "dag")
DATASETS = {"fixture": "fixture", "10x": "synthetic-10x"}
RUN_SUITE_NAMES = {"pages": "sweep-pages", "api": "sweep-api", "dag": "dag_scale"}
RAW_ROOT = REPO_ROOT / ".agents" / "tmp" / "sql-sweep"
REPORT_DIR = REPO_ROOT / ".agents" / "reports" / "perf"
# One list for tagging (browser side) and for the report, so a request type can't be awaited but not counted.
from tests.e2e.sql_sweep import BACKEND_TYPES  # noqa: E402

# Page routes in app.url_map the sweep does not visit, and why. Anything else unvisited is reported as missing.
EXCLUDED_PAGES: list[tuple[str, str]] = [
    (r"^/(pricing|privacy|terms)$", "public marketing page, not a core app page"),
    (r"^/stories/<>$", "public Hub story page, no signed-in app shell"),
    (r"^/invite/<>$", "sign-up invitation, outside the signed-in app"),
    (r"^/oauth/", "OAuth consent screen for AI assistants; covered by test_mcp_oauth_consent"),
    (r"^/portal", "contract-manufacturing portal: separate customer surface, founder call R11"),
    (r"^/auth/", "JSON auth endpoint, profiled as an XHR of every page"),
    (r"^/org(/|$)", "JSON org endpoint, profiled as an XHR of every page"),
    (r"^/(crm/static|ui/shared)/", "static files"),
    (r"^/crm/xero/", "Xero OAuth hand-off, needs a live Xero tenant"),
    (r"^/(complaint|settings|workflow-engine/settings)$", "legacy URL that redirects to a visited page"),
    (r"^/compliant/nz-alcohol/evidence$", "legacy URL that redirects to a visited page"),
    (r"^/core/flows/create$", "redirects to the wizard's first page"),
    (r"^/core/flows/create/step/<>$", "legacy numbered wizard step, redirects to the named step pages"),
    (r"^/core/flows/executions/step$", "legacy step page, superseded by /core/executions/<>/steps/<>/record"),
    (r"^/core/site-transfers/<>/docket$", "printable docket, reached only from a dispatched transfer"),
    (r"^/hub/.+/<>(/edit)?$", "Hub detail page: needs a second business's records (follow-up)"),
    (r"^/dashboard$", "legacy URL that redirects to /core/dashboard (visited)"),
    (r"^/(favicon\.ico|healthcheck)$", "not a page: favicon and the load balancer's health check"),
    (r"^/hub/moderation$", "platform-admin only: 404 for every tenant user"),
    (r"^/core/tasks$", "redirect shim to /core?tab=tasks (visited as /core)"),
    (r"^/crm/tastings$", "redirect shim to /crm/tasks?type=tasting (visited as /crm/tasks)"),
    (r"^/compliant/nz-alcohol/np3-audit$", "redirect shim to /compliant/nz-alcohol/food-safety (visited)"),
]


def _norm_rule(rule: str) -> str:
    return re.sub(r"<[^>]+>", "<>", rule.split("?", 1)[0]).rstrip("/") or "/"


# --------------------------------------------------------------------------------------
# Private database
# --------------------------------------------------------------------------------------


def _guard_environment() -> None:
    env = os.environ.get("ENVIRONMENT", "")
    if env and env != "local":
        sys.exit(f"Refusing to run with ENVIRONMENT={env!r}: the sweep runs locally (ENVIRONMENT unset) only.")


def _db_config(worker: str) -> dict[str, Any]:
    os.environ["PYTEST_XDIST_WORKER"] = worker
    from app.utils.config_loader import config

    base = config.get("database", "name", "workflow-engine-test-db")
    name = config.db_name
    if name == base or not name.endswith(f"_{worker}"):
        sys.exit(f"Refusing to run: {name!r} is not a private copy of {base!r}.")
    return {
        "host": config.db_host,
        "port": config.db_port,
        "user": config.db_user,
        "password": config.db_password,
        "name": name,
        "pool": {
            "pool_size": 5,
            "max_overflow": 10,
        },
    }


def _admin_connect(db: dict[str, Any], dbname: str = "postgres"):
    import psycopg2

    conn = psycopg2.connect(host=db["host"], port=db["port"], user=db["user"], password=db["password"], dbname=dbname)
    conn.autocommit = True
    return conn


def check_worker(worker: str) -> None:
    """Refuse worker names that would point the sweep at somebody else's private DB."""
    if not re.fullmatch(r"[a-z0-9_]{3,32}", worker):
        sys.exit("--worker must be 3-32 of [a-z0-9_]")
    if re.fullmatch(r"gw\d+", worker):
        sys.exit(f"--worker {worker!r} is a pytest-xdist worker name: a concurrent `pytest -n` run owns that DB.")


def _existing_db(cur, name: str) -> tuple[str | None, int] | None:
    """(comment, live connections) for database ``name``, or None when it doesn't exist."""
    cur.execute(
        "SELECT shobj_description(d.oid, 'pg_database'), "
        "(SELECT count(*) FROM pg_stat_activity a WHERE a.datname = d.datname) "
        "FROM pg_database d WHERE d.datname = %s",
        (name,),
    )
    row = cur.fetchone()
    return (row[0], int(row[1])) if row else None


def refuse_foreign_db(existing: tuple[str | None, int] | None, name: str) -> None:
    """Exit unless ``name`` is absent, or is an idle DB an earlier sweep created."""
    if existing is None:
        return
    comment, live = existing
    if comment != SWEEP_DB_MARK:
        sys.exit(
            f"Refusing to drop {name!r}: a sweep didn't create it (a branch's or pytest's private DB?). "
            "Pick another --worker."
        )
    if live:
        sys.exit(f"Refusing to drop {name!r}: {live} live connection(s), another sweep is probably using it.")


def create_private_db(db: dict[str, Any]) -> None:
    from psycopg2 import sql

    name = sql.Identifier(db["name"])
    conn = _admin_connect(db)
    try:
        with conn.cursor() as cur:
            refuse_foreign_db(_existing_db(cur, db["name"]), db["name"])
            # No FORCE: if someone connected since the check, the DROP fails loudly instead of killing them.
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(name))
            cur.execute(sql.SQL("CREATE DATABASE {}").format(name))
            cur.execute(sql.SQL("COMMENT ON DATABASE {} IS {}").format(name, sql.Literal(SWEEP_DB_MARK)))
    finally:
        conn.close()


def drop_private_db(db: dict[str, Any]) -> None:
    from psycopg2 import sql

    conn = _admin_connect(db)
    try:
        with conn.cursor() as cur:
            # No FORCE: a connection left open by the run makes this fail loudly rather than be killed.
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db["name"])))
    finally:
        conn.close()


def server_version(db: dict[str, Any]) -> str | None:
    try:
        conn = _admin_connect(db, db["name"])
    except Exception:  # noqa: BLE001 -- context only
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SHOW server_version")
            return cur.fetchone()[0]
    finally:
        conn.close()


def child_env(worker: str, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "ENVIRONMENT"}
    env.update(
        {
            "PYTEST_XDIST_WORKER": worker,
            "BIZE_SQL_PROFILE": "full",
            "BIZE_CACHE_ENABLED": "0",
            "SQL_SWEEP": "1",
            **extra,
        }
    )
    return env


def migrate(worker: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"], cwd=REPO_ROOT, env=child_env(worker), check=True
    )


# --------------------------------------------------------------------------------------
# Suites
# --------------------------------------------------------------------------------------


def with_pgss(db: dict[str, Any] | None, out: Path, key: str, run) -> int:
    """Run ``run()``; with a pg_stat_statements server, save the before/after diff as ``pgss-<key>.json``."""
    if db is None:
        return run()
    import sql_pgss

    def snap() -> dict[str, dict[str, Any]]:
        conn = _admin_connect(db, db["name"])
        try:
            return sql_pgss.snapshot(conn, db["name"])
        finally:
            conn.close()

    before = snap()
    code = run()
    rows = sql_pgss.diff(before, snap())
    (out / f"pgss-{key}.json").write_text(json.dumps({"server": db.get("server"), "statements": rows}) + "\n")
    return code


def run_pytest(worker: str, target: str, out: Path, extra_env: dict[str, str], extra_args: list[str]) -> int:
    env = child_env(worker, SQL_SWEEP_OUT=str(out), **extra_env)
    cmd = [
        sys.executable,
        "-m",
        "pytest",
        target,
        "-q",
        "-p",
        "no:cacheprovider",
        "-p",
        "no:randomly",
        "-o",
        "addopts=",
        *extra_args,
    ]
    print(f"$ {' '.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=REPO_ROOT, env=env).returncode


# --------------------------------------------------------------------------------------
# bize_dev
# --------------------------------------------------------------------------------------


def db_transport(host: str) -> str:
    return "unix" if str(host).startswith("/") else "tcp"


def dataset_rows_or_none(rows: dict[str, int] | None) -> dict[str, int] | None:
    """The org's row counts for bize_dev, or None when there are none to scale by (never a dict of zeros)."""
    return rows if rows and any(rows.values()) else None


def record_runs(raw: Path, dataset: str, context: dict[str, Any], suites: list[str]) -> dict[str, Any]:
    """One perf_runs row per suite that ran now (a kept file from an earlier run is never recorded twice)."""
    import metrics_db

    recorded: dict[str, Any] = {}
    for suite in suites:
        path = raw / f"{suite}.json"
        if not path.exists():
            continue
        data = json.loads(path.read_text())
        try:
            run_id = metrics_db.record_sql_profile(
                data["snapshot"],
                suite=RUN_SUITE_NAMES[suite],
                dataset=DATASETS[dataset],
                # All zeros means the counts are missing, not an empty org: DETECT divides by these.
                dataset_rows=dataset_rows_or_none(data.get("dataset_rows")),
                concurrency=1,
                cache_state="off",
                db_transport=context["db_transport"],
                config={**context["config"], "suite_option": suite},
            )
            recorded[suite] = run_id
        except metrics_db.MetricsDBUnavailableError as exc:
            recorded[suite] = f"unavailable: {exc}"
        except Exception as exc:  # noqa: BLE001 -- the report still gets written
            recorded[suite] = f"failed: {type(exc).__name__}: {exc}"
    earlier = json.loads((raw / "recorded.json").read_text()) if (raw / "recorded.json").exists() else {}
    (raw / "recorded.json").write_text(json.dumps({**earlier, **recorded}) + "\n")
    return recorded


# --------------------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------------------


def _load(raw: Path, suite: str) -> dict[str, Any] | None:
    path = raw / f"{suite}.json"
    return json.loads(path.read_text()) if path.exists() else None


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def page_routes(app) -> list[str]:
    """Every GET page rule in ``app.url_map``, normalised (``<>`` for each parameter).

    Called inside the pages test process (tests/e2e/test_page_load_audit.py), which has the composed app, and
    saved in ``pages.json``; the private DB is gone by the time the report is built.
    """
    rules = set()
    for rule in app.url_map.iter_rules():
        if "GET" not in rule.methods or rule.rule.startswith(("/api", "/static", "/telemetry", "/.well-known")):
            continue
        if "static" in rule.endpoint:
            continue
        rules.add(_norm_rule(rule.rule))
    return sorted(rules)


def coverage(pages: dict[str, Any] | None, rules: list[str]) -> dict[str, Any]:
    visited = {}
    for page in (pages or {}).get("client", []):
        visited[_norm_rule(page["label"])] = page
    rows = []
    for rule in rules:
        reason = next((why for pattern, why in EXCLUDED_PAGES if re.search(pattern, rule)), None)
        page = visited.get(rule)
        if page is not None:
            ok = page.get("error") is None and isinstance(page.get("status"), int) and page["status"] < 400
            rows.append({"rule": rule, "state": "visited" if ok else "failed", "page": page})
        elif reason:
            rows.append({"rule": rule, "state": "excluded", "why": reason})
        else:
            rows.append({"rule": rule, "state": "missing", "why": "no sweep visit (add it to the page audit)"})
    return {"rows": rows}


def join_requests(pages: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    server = {row["request_id"]: row for row in (pages or {}).get("requests", []) if row.get("request_id")}
    return server


def _fmt(value: Any, digits: int = 1) -> str:
    if value is None:
        return "–"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _scope_table(snapshot: dict[str, Any], kinds: tuple[str, ...], limit: int) -> list[tuple]:
    rows = []
    for name, data in snapshot.get("scopes", {}).items():
        if data["kind"] not in kinds or name == "unscoped":
            continue
        seen = max(data["scopes_seen"], 1)
        repeat = max((fp["max_per_scope"] for fp in data["fingerprints"].values()), default=0)
        rows.append(
            (
                name,
                data["kind"],
                data["scopes_seen"],
                data["max_per_scope"],
                round(data["sql_ms"] / seen, 1),
                _median(data["durations_ms"]),
                repeat,
                round(data["sql_ms"], 1),
            )
        )
    rows.sort(key=lambda r: -r[7])
    return rows[:limit]


def _top_repeats(snapshot: dict[str, Any], limit: int) -> list[tuple]:
    texts = snapshot.get("normalized", {})
    rows = []
    for name, data in snapshot.get("scopes", {}).items():
        if name == "unscoped":
            continue
        for fp, stats in data["fingerprints"].items():
            if stats["max_per_scope"] >= 10:
                rows.append((stats["max_per_scope"], name, fp, (texts.get(fp) or "")[:140]))
    rows.sort(key=lambda r: -r[0])
    return rows[:limit]


def build_report(day: str, commit: str | None) -> str:
    day_root = RAW_ROOT / day
    datasets = [d for d in DATASETS if (day_root / d).is_dir()]
    rules: list[str] = []
    for ds in datasets:
        pages = _load(day_root / ds, "pages")
        if pages and pages.get("rules"):
            rules = pages["rules"]
            break
    out: list[str] = []
    w = out.append
    w(f"# SQL sweep {day} (PERF-SQLPROF-SWEEP)")
    w("")
    w(
        "Generated by `uv run workflow perf sweep` (scripts/sql_sweep.py) from the run's own results: do not edit by "
        "hand, re-run it. Spec `.agents/specs/sql-sweep.md`; design assessment section 3b."
    )
    w("")
    w(f"Commit `{(commit or '?')[:12]}`. Profiler `full`, be-cache forced **off** (`cache_state=off`: every number is ")
    w("Postgres-backed), one client, in-process werkzeug over TLS, private DB `workflow-engine-test_<worker>`.")
    w("Timings are from one laptop with no network between app and DB: compare statement counts, treat ms as a ")
    w("relative signal only. Ranking, N+1 thresholds and baselines are DETECT's job; the lists below are raw.")
    w("")
    # Run table
    w("## Runs")
    w("")
    w("| Dataset | Suite | bize_dev `perf_runs.id` | Dataset rows (org) | pytest exit |")
    w("|---|---|---|---|---|")
    for ds in datasets:
        raw = day_root / ds
        recorded = json.loads((raw / "recorded.json").read_text()) if (raw / "recorded.json").exists() else {}
        exits = json.loads((raw / "exit.json").read_text()) if (raw / "exit.json").exists() else {}
        for suite in SUITES:
            data = _load(raw, suite)
            if data is None:
                continue
            rows = data.get("dataset_rows") or {}
            rows_txt = ", ".join(f"{k} {v}" for k, v in rows.items()) or "–"
            exit_key = "pages" if suite in ("pages", "api") else "dag"
            w(
                f"| {ds} | {RUN_SUITE_NAMES[suite]} | {recorded.get(suite, 'not recorded')} | {rows_txt} | {exits.get(exit_key, '?')} |"
            )
    w("")
    for ds in datasets:
        raw = day_root / ds
        pages, api, dag = _load(raw, "pages"), _load(raw, "api"), _load(raw, "dag")
        w(f"## Dataset `{ds}`")
        w("")
        if pages:
            cov = coverage(pages, rules)
            server = join_requests(pages)
            counts = {
                s: sum(1 for r in cov["rows"] if r["state"] == s) for s in ("visited", "failed", "missing", "excluded")
            }
            in_scope = counts["visited"] + counts["failed"] + counts["missing"]
            backend = [row for p in pages["client"] for row in p["requests"] if row["resource_type"] in BACKEND_TYPES]
            joined = [row for row in backend if row["request_id"] in server]
            assets = [
                row for p in pages["client"] for row in p["requests"] if row["resource_type"] not in BACKEND_TYPES
            ]
            asset_sql = [
                server[r["request_id"]]
                for r in assets
                if r["request_id"] in server and server[r["request_id"]]["queries"]
            ]
            endpoints = {server[r["request_id"]]["scope"] for r in joined}
            w(
                f"**Pages:** {counts['visited']}/{in_scope} core page routes visited cleanly "
                f"({counts['failed']} failed, {counts['missing']} missing; {counts['excluded']} excluded with a reason). "
                f"**Requests:** {len(backend)} backend requests (document + XHR/fetch), {len(joined)} joined to a "
                f"server scope by `X-Request-ID` ({len(backend) - len(joined)} not), {len(endpoints)} distinct "
                f"endpoints. {len(assets)} asset requests, {len(asset_sql)} of them ran SQL."
            )
            w("")
            w("### Highest SQL per request (pages suite)")
            w("")
            w(
                "| Endpoint scope | Kind | Requests | Max statements | SQL ms / req | p50 wall ms | Max repeats of one statement | Total SQL ms |"
            )
            w("|---|---|---|---|---|---|---|---|")
            for row in _scope_table(pages["snapshot"], ("api", "page"), 15):
                w("| `" + row[0] + "` | " + " | ".join(_fmt(v) for v in row[1:]) + " |")
            unscoped = pages["snapshot"].get("scopes", {}).get("unscoped")
            if unscoped and unscoped.get("calls"):
                w(
                    f"{unscoped['calls']} statements ran outside any request scope (`unscoped`). These are the pytest "
                    "thread's own fixture setup (inserting the processes, contacts and contracts the pages show), "
                    "not request SQL that escaped attribution, and they are left out of the tables above."
                )
                w("")
        if api:
            server_api = {row["request_id"]: row for row in api.get("requests", [])}
            w("### API replay (every GET the pages fired, plus `budgets.json` GETs)")
            w("")
            w(
                f"{len(api['client'])} URLs replayed {os.environ.get('SQL_SWEEP_API_SAMPLES', '5')}x each. "
                f"{len(api.get('not_replayed', []))} non-GET requests seen and not replayed (they write)."
            )
            w("")
            w("| URL | Endpoint | Status | Statements (max) | SQL ms p50 | Wall ms p50 |")
            w("|---|---|---|---|---|---|")
            rows = []
            for entry in api["client"]:
                hits = [server_api[s["request_id"]] for s in entry["samples"] if s["request_id"] in server_api]
                statuses = sorted({s["status"] for s in entry["samples"]})
                rows.append(
                    (
                        entry["url"],
                        hits[0]["scope"] if hits else "(not joined)",
                        "/".join(str(s) for s in statuses),
                        max((h["queries"] for h in hits), default=None),
                        _median([h["sql_ms"] for h in hits]),
                        _median([h["duration_ms"] for h in hits]),
                    )
                )
            rows.sort(key=lambda r: -(r[3] or 0))
            for r in rows:
                url = r[0] if len(r[0]) <= 90 else r[0][:87] + "..."
                w(f"| `{url}` | `{r[1]}` | {r[2]} | {_fmt(r[3])} | {_fmt(r[4])} | {_fmt(r[5])} |")
            w("")
            if api.get("not_replayed"):
                w(
                    "Not replayed (writes): "
                    + ", ".join(sorted({f"`{r['method']} {r['path']}`" for r in api["not_replayed"]}))
                    + "."
                )
                w("")
        if dag:
            w("### DAG engine and non-HTTP operations")
            w("")
            w("The DAG module builds its own orgs, so the dataset does not change these numbers (it is re-run per")
            w("dataset only so each dataset's bize_dev run is complete).")
            w("One row per operation and size. *Runs* is how many times it ran at that size (step completion runs")
            w("once per layer or batch); statements are the most any one run issued; SQL and wall ms are per-run p50.")
            w("")
            w(
                "| Operation [size] | Runs | Result | Max statements | SQL ms p50 | Wall ms p50 | Max repeats of one statement |"
            )
            w("|---|---|---|---|---|---|---|")
            scopes = dag["snapshot"]["scopes"]
            seen_scopes: dict[str, bool] = {}
            for op in dag.get("operations", []):
                seen_scopes[op["scope"]] = seen_scopes.get(op["scope"], True) and bool(op.get("ok"))
            for scope_name, ok in seen_scopes.items():
                data = scopes.get(scope_name, {})
                repeat = max((fp["max_per_scope"] for fp in data.get("fingerprints", {}).values()), default=None)
                w(
                    f"| `{scope_name}` | {_fmt(data.get('scopes_seen'))} | {'ok' if ok else 'error'} | "
                    f"{_fmt(data.get('max_per_scope'))} | {_fmt(_median(data.get('sql_durations_ms', [])))} | "
                    f"{_fmt(_median(data.get('durations_ms', [])))} | {_fmt(repeat)} |"
                )
            w("")
        for key, label in (("pages", "pages + api replay"), ("dag", "DAG module")):
            pgss = _load(raw, f"pgss-{key}")
            if not pgss:
                continue
            stmts = pgss["statements"]
            w(f"### `pg_stat_statements` on the throwaway server ({label})")
            w("")
            w(
                f"{len(stmts)} distinct statements (`queryid`) ran {sum(r['calls'] for r in stmts)} times. Diff of two "
                "snapshots taken around the pytest run, on the sweep's own `postgres:16` (never `:8401`). Busiest "
                "15 by total execution time; constants are `$n`, as the extension stores them."
            )
            w("")
            w("| Total ms | Calls | Mean ms | Shared hit / read | Temp blks | Statement (truncated) |")
            w("|---|---|---|---|---|---|")
            for r in stmts[:15]:
                text = r["query"].replace("|", "\\|").replace("\n", " ")[:110]
                temp = int(r["temp_blks_read"] + r["temp_blks_written"])
                w(
                    f"| {r['total_exec_time']:.1f} | {r['calls']} | {r['mean_exec_ms']:.2f} | "
                    f"{int(r['shared_blks_hit'])} / {int(r['shared_blks_read'])} | {temp} | `{text}` |"
                )
            w("")
        snaps = [d["snapshot"] for d in (pages, api, dag) if d]
        repeats = [r for s in snaps for r in _top_repeats(s, 10)]
        if repeats:
            repeats.sort(key=lambda r: -r[0])
            w("### Statements repeated 10+ times inside one request or operation (N+1 candidates, unranked)")
            w("")
            w("| Repeats | Scope | Fingerprint | Normalised statement (truncated) |")
            w("|---|---|---|---|")
            seen = set()
            for r in repeats:
                if (r[1], r[2]) in seen:
                    continue
                seen.add((r[1], r[2]))
                text = r[3].replace("|", "\\|")
                w(f"| {r[0]} | `{r[1]}` | `{r[2]}` | `{text}` |")
                if len(seen) >= 15:
                    break
            w("")
    # Coverage inventory, from the fixture run if present, else whatever ran
    base = next((day_root / d for d in ("fixture", "10x") if (day_root / d / "pages.json").exists()), None)
    if base is not None:
        pages = _load(base, "pages")
        server = join_requests(pages)
        cov = coverage(pages, rules)
        w(f"## Coverage inventory: page → backend requests → scope (from `{base.name}`)")
        w("")
        w("Every GET page rule in `app.url_map`. *Profiled* means every backend request the page fired was joined to")
        w("its server scope by `X-Request-ID`, whether or not that scope ran any statements (a public page that runs")
        w("no SQL is still profiled, with 0). Statements are per request; `×n` means the page fired it n times.")
        w("")
        w("| Page | State | Backend requests → endpoint scope (statements) | Profiled |")
        w("|---|---|---|---|")
        for row in cov["rows"]:
            if row["state"] in ("visited", "failed"):
                page = row["page"]
                parts: dict[str, list[int]] = {}
                unjoined = 0
                for req in page["requests"]:
                    if req["resource_type"] not in BACKEND_TYPES:
                        continue
                    hit = server.get(req["request_id"])
                    if hit is None:
                        unjoined += 1
                        continue
                    parts.setdefault(hit["scope"], []).append(hit["queries"])
                desc = ", ".join(
                    f"`{scope}` ({max(qs)}{f' ×{len(qs)}' if len(qs) > 1 else ''})" for scope, qs in parts.items()
                )
                if unjoined:
                    desc += f", {unjoined} not joined"
                state = (
                    "visited" if row["state"] == "visited" else f"failed ({page.get('status') or page.get('error')})"
                )
                profiled = "yes" if row["state"] == "visited" and not unjoined else "partial" if parts else "no"
                w(f"| `{row['rule']}` | {state} | {desc or '–'} | {profiled} |")
            else:
                w(f"| `{row['rule']}` | {row['state']} | {row['why']} | no |")
        w("")
    dag_base = next((day_root / d for d in ("fixture", "10x") if (day_root / d / "dag.json").exists()), None)
    if dag_base is not None:
        dag = _load(dag_base, "dag")
        w("## DAG operations covered")
        w("")
        w("| Operation | Entry point | Sizes run | Note |")
        w("|---|---|---|---|")
        by_op: dict[str, dict[str, Any]] = {}
        for op in dag.get("operations", []):
            entry = by_op.setdefault(op["op"], {"entry": op.get("entry", ""), "sizes": [], "note": op.get("note", "")})
            entry["sizes"].append(op["size"] + ("" if op.get("ok") else " (error)"))
        for name, entry in by_op.items():
            w(f"| `{name}` | `{entry['entry']}` | {', '.join(entry['sizes'])} | {entry['note']} |")
        w("")
    w("## Existing benchmarked workflows")
    w("")
    w("| Workflow | Reused how |")
    w("|---|---|")
    w(
        "| `tests/e2e/test_page_load_audit.py` (~60 pages, cold/warm) | It *is* the pages driver: sweep mode adds request tagging, the Hub pages and three missing core pages. |"
    )
    w(
        "| `tests/e2e/test_perf_budgets.py` (14 pages, 17 APIs, budgets, baseline) | Unchanged and still the gate. Its GET `measure.api` list is folded into the api replay; its own runs keep feeding `perf_baseline`. |"
    )
    w(
        "| `tests/dag_traversal_helpers.py` builders | The DAG module builds its graphs with the same repositories and the large-linear builder. |"
    )
    w(
        "| `scripts/perf_cache_baseline.py` (be-cache, Home endpoints at 1x/10x) | Its seeder is the `10x` dataset (`seed_rows`, same ratios and seed). Its own timing loop stays as it is. |"
    )
    w(
        "| 10 flat-count scaling tests (costing ×7, planning ×2, inventory) and `test_dag_traversal` / `test_traceability` counts | Left as assertions in the normal suite; their endpoints and operations are covered by the pages/api replay and the DAG module. Moving them onto `count_queries()` is CORE's follow-up. |"
    )
    w("")
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------------------


def print_summary(raw: Path) -> None:
    for suite in SUITES:
        data = _load(raw, suite)
        if not data:
            continue
        snap = data["snapshot"]
        kinds = ("api", "page") if suite != "dag" else ("dag", "op")
        print(f"\n{RUN_SUITE_NAMES[suite]}: {len(snap['scopes'])} scopes, {len(snap['normalized'])} fingerprints")
        for row in _scope_table(snap, kinds, 8):
            print(f"  {row[7]:>9.1f} ms SQL  {row[3]:>5} max stmts  {row[0]}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--dataset", choices=sorted(DATASETS), default="fixture")
    ap.add_argument("--suite", default="pages,api,dag", help="comma list of pages, api, dag")
    ap.add_argument("--worker", default=DEFAULT_WORKER, help="private DB suffix (PYTEST_XDIST_WORKER)")
    ap.add_argument("--dag-sizes", choices=["default", "full"], default="full")
    ap.add_argument("--routes", default="", help="only these page labels (PAGE_LOAD_ROUTES), space separated")
    ap.add_argument("--keep-db", action="store_true", help="leave the private DB for inspection")
    ap.add_argument("--no-record", action="store_true", help="do not write to bize_dev")
    ap.add_argument(
        "--pgss",
        action="store_true",
        help="run on a throwaway postgres:16 with pg_stat_statements (needs docker); never the shared server",
    )
    ap.add_argument("--report-only", action="store_true", help="rebuild today's report from saved results")
    ap.add_argument("--date", default=date.today().isoformat())
    args = ap.parse_args(argv)
    _guard_environment()
    check_worker(args.worker)
    suites = [s.strip() for s in args.suite.split(",") if s.strip()]
    unknown = set(suites) - set(SUITES)
    if unknown:
        sys.exit(f"unknown suite(s): {sorted(unknown)}")
    if "api" in suites and "pages" not in suites:
        print("api replays what the pages suite discovers: running pages too", file=sys.stderr)
        suites.insert(0, "pages")

    box = None
    if args.pgss and not args.report_only:
        import sql_pgss

        os.environ["PYTEST_XDIST_WORKER"] = args.worker
        from app.utils.config_loader import config

        box = sql_pgss.start_throwaway(config.db_user, config.db_password)
        # Children inherit these; config_loader honours them only for a private (PYTEST_XDIST_WORKER) DB.
        os.environ["BIZE_PRIVATE_DB_HOST"] = box.host
        os.environ["BIZE_PRIVATE_DB_PORT"] = str(box.port)
        print(f"pg_stat_statements server: container {box.container} on {box.host}:{box.port}", flush=True)
        if not args.keep_db:
            import atexit

            atexit.register(box.stop)  # also on a refusal (sys.exit) before the run starts
    db = _db_config(args.worker)
    if box is not None:
        sql_pgss.refuse_shared(db["port"])
        db["server"] = f"throwaway {sql_pgss.IMAGE} {box.container}"
    raw = RAW_ROOT / args.date / args.dataset
    if not args.report_only:
        raw.mkdir(parents=True, exist_ok=True)
        # Only this run's suites are replaced: a pages-only re-run keeps the day's DAG results.
        for suite in suites:
            (raw / f"{suite}.json").unlink(missing_ok=True)
        print(f"private DB {db['name']} on {db['host']}:{db['port']}: creating and migrating", flush=True)
        create_private_db(db)
        exits: dict[str, int] = {}
        try:
            migrate(args.worker)
            pgss_db = None
            if box is not None:
                conn = _admin_connect(db, db["name"])
                try:
                    sql_pgss.ensure_extension(conn)
                finally:
                    conn.close()
                pgss_db = db
            for suite in suites:
                (raw / f"pgss-{'dag' if suite == 'dag' else 'pages'}.json").unlink(missing_ok=True)
            if "pages" in suites:
                exits["pages"] = with_pgss(
                    pgss_db,
                    raw,
                    "pages",
                    lambda: run_pytest(
                        args.worker,
                        "tests/e2e/test_page_load_audit.py",
                        raw,
                        {
                            "SQL_SWEEP_SUITES": ",".join(s for s in suites if s != "dag"),
                            "SQL_SWEEP_DATASET": args.dataset,
                            "PAGE_LOAD_ROUTES": args.routes,
                        },
                        [],
                    ),
                )
            if "dag" in suites:
                exits["dag"] = with_pgss(
                    pgss_db,
                    raw,
                    "dag",
                    lambda: run_pytest(
                        args.worker,
                        "tests/test_sql_sweep_dag.py",
                        raw,
                        {"SQL_SWEEP_DAG_SIZES": args.dag_sizes, "SQL_SWEEP_DATASET": args.dataset},
                        [],
                    ),
                )
            earlier = json.loads((raw / "exit.json").read_text()) if (raw / "exit.json").exists() else {}
            (raw / "exit.json").write_text(json.dumps({**earlier, **exits}) + "\n")
            context = {
                "db_transport": db_transport(db["host"]),
                "config": {
                    "profile_mode": "full",
                    "pool": db["pool"],
                    "pg_version": server_version(db),
                    "api_samples": int(os.environ.get("SQL_SWEEP_API_SAMPLES", "5")),
                    "dag_sizes": args.dag_sizes,
                    "routes": args.routes or "all",
                    "server": "werkzeug-threaded-inprocess",
                    "db_server": "throwaway-pgss" if box is not None else "shared-test-server",
                },
            }
            if not args.no_record:
                recorded = record_runs(raw, args.dataset, context, suites)
                print(f"bize_dev perf_runs: {recorded}")
        finally:
            if args.keep_db:
                print(f"kept {db['name']}" + (f" in container {box.container}" if box else ""))
            elif box is not None:
                box.stop()  # the whole throwaway server goes, private DB and all
            else:
                drop_private_db(db)
        print_summary(raw)

    from metrics_db import provenance

    report = REPORT_DIR / f"sql-sweep-{args.date}.md"
    report.write_text(build_report(args.date, provenance().get("commit_sha")))
    print(f"\nreport: {report.relative_to(REPO_ROOT)}")
    if not args.no_record:
        # DETECT: rank, compare with the main baseline and write sql-detect-<date>.md from bize_dev.
        env = {k: v for k, v in os.environ.items() if k not in ("PYTEST_XDIST_WORKER", "ENVIRONMENT")}
        env = {k: v for k, v in env.items() if not k.startswith("BIZE_PRIVATE_DB_")}
        subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts" / "perf_triage.py"),
                "--sql",
                "--write-report",
                "--date",
                args.date,
            ],
            cwd=REPO_ROOT,
            env=env,
            check=False,
        )
    failed = {
        k: v
        for k, v in (json.loads((raw / "exit.json").read_text()) if (raw / "exit.json").exists() else {}).items()
        if v
    }
    if failed:
        print(f"pytest exit codes: {failed} (see the run output; failures are listed in the report)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
