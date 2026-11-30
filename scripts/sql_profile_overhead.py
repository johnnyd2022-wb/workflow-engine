#!/usr/bin/env python3
"""Measure the SQL profiler's overhead (PERF-SQLPROF-CORE) in off, counts and full modes.

Boots the app in-process against the test database, seeds one throwaway org with ``--items``
inventory items, signs in through the real login form, then times ``--requests`` calls to an
endpoint per mode for ``--rounds`` rounds. The mode order rotates every round so drift (cache
warm-up, autovacuum) is spread evenly. The org is purged afterwards.

Also times the per-statement handler cost with no database in the way (a pure-Python microbench).

Run against a private test DB, never the shared one or anything real:

    PYTEST_XDIST_WORKER=<x> env -u ENVIRONMENT uv run --extra dev python scripts/sql_profile_overhead.py
    ... --endpoint /api/core/inventory --items 300 --rounds 6 --requests 40 --json

Nothing is written to bize_dev: the numbers go to stdout (and into the MR that changes the profiler).
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

MODES = ("off", "counts", "full")


def _pct(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered) - 1, round(pct / 100 * len(ordered)) - 1))]


def _set_mode(engine, mode: str) -> None:
    from app.observability import sql_profile

    sql_profile.uninstall()
    if mode != "off":
        sql_profile.install(engine, mode)


def microbench(n: int = 200_000) -> dict[str, float]:
    """µs per statement for the cursor handlers alone, inside an open scope."""
    from types import SimpleNamespace

    from app.observability import sql_profile

    statement = "SELECT inventory_items.id, inventory_items.name FROM inventory_items WHERE inventory_items.org_id = %(org_id_1)s::UUID AND inventory_items.id IN (__[POSTCOMPILE_id_1]) ORDER BY inventory_items.name LIMIT %(param_1)s"
    out = {}
    for mode in ("counts", "full"):
        sql_profile._set_mode(mode)
        with sql_profile._operation("bench", "op", {}):
            ctx = SimpleNamespace()
            t0 = time.perf_counter()
            for _ in range(n):
                sql_profile._before_cursor_execute(None, None, statement, None, ctx, False)
                sql_profile._after_cursor_execute(None, None, statement, None, ctx, False)
            out[f"{mode}_us_per_statement"] = (time.perf_counter() - t0) / n * 1e6
    sql_profile._set_mode("off")
    t0 = time.perf_counter()
    for _ in range(n):
        with sql_profile.operation("bench"):
            pass
    out["off_operation_us"] = (time.perf_counter() - t0) / n * 1e6
    sql_profile.reset()
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--endpoint", default="/api/core/inventory")
    ap.add_argument("--items", type=int, default=300)
    ap.add_argument("--rounds", type=int, default=6)
    ap.add_argument("--requests", type=int, default=40)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if not os.environ.get("PYTEST_XDIST_WORKER"):
        print("refusing to run without PYTEST_XDIST_WORKER (use a private test DB)", file=sys.stderr)
        return 2
    os.environ["BIZE_SQL_PROFILE"] = "off"  # boot bare; this script switches modes itself

    from app.api.app_factory import create_app
    from app.core.db import db_session, engine
    from app.observability import sql_profile
    from tests.factories import DEFAULT_TEST_PASSWORD, InventoryItemFactory, OrganisationFactory, UserFactory
    from tests.org_purge import purge_orgs

    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    org = OrganisationFactory()
    email = f"sqlprof-overhead-{org.id.hex[:8]}@example.test"
    UserFactory(org_id=org.id, email=email)
    for i in range(args.items):
        InventoryItemFactory(org_id=org.id, name=f"Overhead item {i:04d}")
    db_session().commit()
    db_session.remove()

    try:
        client = app.test_client()
        client.environ_base.update({"wsgi.url_scheme": "https", "HTTP_X_FORWARDED_PROTO": "https"})
        login = client.post("/auth/login", json={"email": email, "password": DEFAULT_TEST_PASSWORD})
        if login.status_code != 200:
            print(f"login failed: {login.status_code}", file=sys.stderr)
            return 1

        samples: dict[str, list[float]] = {mode: [] for mode in MODES}
        statements = None
        for round_no in range(args.rounds):
            order = MODES[round_no % 3 :] + MODES[: round_no % 3]
            for mode in order:
                _set_mode(engine, mode)
                for _ in range(5):  # warm-up per mode
                    client.get(args.endpoint)
                sql_profile.reset()
                for _ in range(args.requests):
                    t0 = time.perf_counter()
                    resp = client.get(args.endpoint)
                    samples[mode].append((time.perf_counter() - t0) * 1000.0)
                    if resp.status_code != 200:
                        print(f"{args.endpoint} returned {resp.status_code}", file=sys.stderr)
                        return 1
                if mode == "counts" and statements is None:
                    scopes = sql_profile.snapshot()["scopes"]
                    statements = max((s["max_per_scope"] for s in scopes.values() if s["kind"] == "api"), default=0)
        _set_mode(engine, "off")

        base = statistics.median(samples["off"])
        report = {
            "endpoint": args.endpoint,
            "items": args.items,
            "statements_per_request": statements,
            "requests_per_mode": len(samples["off"]),
            "modes": {
                mode: {
                    "median_ms": round(statistics.median(values), 3),
                    "p95_ms": round(_pct(values, 95), 3),
                    "delta_median_ms": round(statistics.median(values) - base, 3),
                    "delta_pct": round((statistics.median(values) - base) / base * 100, 2),
                }
                for mode, values in samples.items()
            },
            "microbench": {k: round(v, 3) for k, v in microbench().items()},
        }
    finally:
        session = db_session()
        try:
            purge_orgs(session, [org.id])
        finally:
            session.close()
            db_session.remove()

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"{report['endpoint']}: {report['statements_per_request']} statements/request, {args.items} items, "
              f"{report['requests_per_mode']} requests per mode")  # fmt: skip
        for mode, row in report["modes"].items():
            print(f"  {mode:6} median {row['median_ms']:8.3f} ms  p95 {row['p95_ms']:8.3f} ms  "
                  f"delta {row['delta_median_ms']:+.3f} ms ({row['delta_pct']:+.2f}%)")  # fmt: skip
        for key, value in report["microbench"].items():
            print(f"  {key}: {value:.3f} µs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
