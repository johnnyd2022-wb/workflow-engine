#!/usr/bin/env python3
"""Measure every parameter-free GET /api route for a seeded tenant: the evidence for the cache audit.

SYNTHETIC tenant, private test DB only (PYTEST_XDIST_WORKER must name it). For each route: p50 wall,
p50 app CPU, statements, DB-driver time and response bytes over ``--runs`` requests after a warm-up,
plus the tables the statements touched (app/core/cache/observe.py). Routes that need path parameters
are listed as skipped. In-process (Flask test client): compare routes, don't quote as production latency.

    PYTEST_XDIST_WORKER=cachex BIZE_CACHE_ENABLED=0 env -u ENVIRONMENT \\
        uv run python scripts/perf_cache_audit.py --email <login> --json audit.json
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", required=True)
    ap.add_argument("--runs", type=int, default=5)
    ap.add_argument("--json")
    ap.add_argument("--prefix", default="/api/")
    args = ap.parse_args()

    from perf_cache_baseline import PASSWORD, QueryMeter, _guard

    _guard()
    from app.api.app_factory import create_app
    from app.core.cache.observe import observe_tables
    from app.core.db import engine

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    r = client.post("/auth/login", json={"email": args.email, "password": PASSWORD})
    if r.status_code != 200:
        sys.exit(f"login failed: {r.status_code}")
    meter = QueryMeter(engine)
    rows, skipped = [], []
    rules = sorted(
        {(rule.rule, rule.endpoint) for rule in app.url_map.iter_rules() if "GET" in (rule.methods or set())}
    )
    for path, endpoint in rules:
        if not path.startswith(args.prefix):
            continue
        if "<" in path:
            skipped.append(path)
            continue
        try:
            first = client.get(path)
        except Exception as exc:  # a route that cannot run without context: record and move on
            rows.append({"path": path, "endpoint": endpoint, "error": type(exc).__name__})
            continue
        if first.status_code >= 400 or first.mimetype not in ("application/json", "text/html"):
            rows.append({"path": path, "endpoint": endpoint, "status": first.status_code})
            continue
        walls, cpus, qs, qms = [], [], [], []
        with observe_tables(engine) as (seen, _stmts):
            for _ in range(args.runs):
                meter.reset()
                c0, t0 = time.process_time(), time.perf_counter()
                resp = client.get(path)
                walls.append((time.perf_counter() - t0) * 1000)
                cpus.append((time.process_time() - c0) * 1000)
                qs.append(meter.count)
                qms.append(meter.seconds * 1000)
        rows.append(
            {
                "path": path,
                "endpoint": endpoint,
                "status": resp.status_code,
                "p50_ms": round(statistics.median(walls), 1),
                "cpu_ms": round(statistics.median(cpus), 1),
                "statements": max(qs),
                "db_ms": round(statistics.median(qms), 1),
                "bytes": len(resp.data),
                "tables": sorted(seen),
                "cache_control": resp.headers.get("Cache-Control"),
            }
        )
    rows.sort(key=lambda x: -(x.get("cpu_ms") or 0))
    out = {"synthetic": True, "measured": rows, "skipped_path_params": skipped}
    if args.json:
        Path(args.json).write_text(json.dumps(out, indent=2) + "\n")
    for x in rows[:40]:
        if "p50_ms" in x:
            print(f"{x['cpu_ms']:7.1f} cpu {x['p50_ms']:7.1f} ms {x['statements']:3d} q {x['bytes']:>9d} B  {x['path']}")
    print(f"{len(rows)} measured/attempted, {len(skipped)} skipped (path params)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
