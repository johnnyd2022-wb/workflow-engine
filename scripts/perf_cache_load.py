#!/usr/bin/env python3
"""Before/after load comparison for be-cache (wb PERF-CACHE). SYNTHETIC tenants, private test DB only.

N client processes (each its own app and DB pool, like gunicorn workers) run a closed loop (no think
time, so this measures saturation, not a realistic arrival rate) over several tenants:
60% /api/core/dashboard/summary, 20% /api/core/system-findings, 20% /api/core/changes. One more
process writes: every ``--write-ms`` it upserts a Xero invoice for a random tenant and commits, so
generations move under the readers (far more often than a real Xero sync, on purpose).

Per scenario it reports request throughput, p50/p95/p99 latency per endpoint, DB statements per
request, client-process CPU per request (Python side), and Postgres-side deltas for the private DB
(``pg_stat_database``: transactions, rows returned/fetched, block reads/hits). Scenarios:

  off      BIZE_CACHE_ENABLED=0 (today's behaviour)
  on       cache on, warm after the first reads
  cold     cache on, be-cache flushed right before the run
  outage   cache on, be-cache unreachable (port 1): every read falls back to Postgres

Limits: one host (no network between app, DB and Valkey), test-client WSGI calls (no gunicorn, TLS or
HTTP parsing), Python CPU only, a warm Postgres. Numbers compare scenarios with each other; they are
not production latency.

    PYTEST_XDIST_WORKER=cache BE_CACHE_PASSWORD=... env -u ENVIRONMENT \\
        uv run python scripts/perf_cache_load.py --tenants 6 --scale 3 --procs 4 --seconds 30
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import random
import resource
import sys
import time
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

MIX = [("summary", "/api/core/dashboard/summary?window_days=30")] * 3 + [
    ("findings", "/api/core/system-findings"),
    ("changes", "/api/core/changes"),
]


def _client_proc(tenants, seconds, scenario_env, queue, seed, barrier=None, warmup=0, rps=0):
    os.environ.update(scenario_env)
    from perf_cache_baseline import PASSWORD, QueryMeter

    from app.api.app_factory import create_app
    from app.core.cache import metrics as cache_metrics
    from app.core.db import engine

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    clients = []
    for _org, email in tenants:
        c = app.test_client()
        c.environ_base["wsgi.url_scheme"] = "https"
        c.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
        r = c.post("/auth/login", json={"email": email, "password": PASSWORD})
        assert r.status_code == 200, r.data[:200]
        clients.append(c)
    meter = QueryMeter(engine)
    rng = random.Random(seed)
    lat: dict[str, list[float]] = {}
    statuses: dict[int, int] = {}
    deadline = time.perf_counter() + warmup
    while time.perf_counter() < deadline:
        for client in clients:
            assert client.get(MIX[0][1]).status_code == 200
    if barrier is not None:
        barrier.wait(180)
        barrier.wait(180)
    meter.reset()
    cache_metrics.reset()
    peak_checkouts = 0

    def count_checkout(*_):
        nonlocal peak_checkouts
        peak_checkouts = max(peak_checkouts, engine.pool.checkedout())

    from sqlalchemy import event

    event.listen(engine, "checkout", count_checkout)
    ru0 = resource.getrusage(resource.RUSAGE_SELF)
    start = time.perf_counter()
    n = 0
    while time.perf_counter() - start < seconds:
        scheduled = start + n / rps if rps else None
        if scheduled is not None:
            if scheduled >= start + seconds:
                break
            time.sleep(max(0, scheduled - time.perf_counter()))
        c = clients[n % len(clients)]
        kind, url = rng.choice(MIX)
        t0 = scheduled if scheduled is not None else time.perf_counter()
        resp = c.get(url)
        lat.setdefault(kind, []).append((time.perf_counter() - t0) * 1000)
        statuses[resp.status_code] = statuses.get(resp.status_code, 0) + 1
        n += 1
    elapsed = time.perf_counter() - start
    ru1 = resource.getrusage(resource.RUSAGE_SELF)
    cpu = (ru1.ru_utime - ru0.ru_utime) + (ru1.ru_stime - ru0.ru_stime)
    queue.put(
        {
            "requests": n,
            "elapsed": elapsed,
            "latency": lat,
            "statuses": statuses,
            "queries": meter.count,
            "query_seconds": meter.seconds,
            "cpu_seconds": cpu,
            "peak_checkouts": peak_checkouts,
            "cache": cache_metrics.snapshot(),
        }
    )


def _writer_proc(org_ids, seconds, write_ms, queue, barrier=None):
    from app.core.db import db_session
    from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository

    rng = random.Random(7)
    db = db_session()
    n = 0
    if barrier is not None:
        barrier.wait(180)
        barrier.wait(180)
    start = time.perf_counter()
    while time.perf_counter() - start < seconds:
        org = rng.choice(org_ids)
        XeroInvoiceRepository(db).upsert_invoice(
            org_id=org,
            xero_invoice_id=uuid.uuid4().hex,
            xero_tenant_id="load",
            contact_id=None,
            invoice_type="ACCREC",
            status="AUTHORISED",
            sub_total=Decimal("10.00"),
            total_tax=Decimal("1.50"),
            total=Decimal("11.50"),
            amount_due=Decimal("11.50"),
            amount_paid=Decimal("0"),
            currency_code="NZD",
            date=date.today(),
            due_date=date.today(),
        )
        db.commit()
        n += 1
        time.sleep(write_ms / 1000)
    db_session.remove()
    queue.put({"writes": n})


def _pg_stats():
    from sqlalchemy import text

    from app.core.db import engine
    from app.utils.config_loader import config

    with engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT xact_commit + xact_rollback AS xacts, tup_returned, tup_fetched, blks_read, blks_hit "
                "FROM pg_stat_database WHERE datname = :d"
            ),
            {"d": config.db_name},
        ).one()
    return dict(row._mapping)


def _flush_cache(url):
    import redis

    r = redis.Redis.from_url(url)
    keys = list(r.scan_iter(match="bc:1:*"))
    if keys:
        r.delete(*keys)
    r.close()
    return len(keys)


def run_scenario(name, tenants, args, cache_url, *, paired=False, window=None):
    env = {"BIZE_CACHE_ENABLED": "0"} if name == "off" else {"BIZE_CACHE_ENABLED": "1", "BIZE_CACHE_URL": cache_url}
    if name == "outage":
        env["BIZE_CACHE_URL"] = "redis://:x@127.0.0.1:1/0"
    if paired:
        # Use the deployment's actual endpoints. Reset prior writes, letting the
        # existing triggers advance the generation instead of reusing cache keys.
        env.pop("BIZE_CACHE_URL", None)
        from sqlalchemy import text

        from app.core.db import engine

        with engine.begin() as conn:
            conn.execute(text("DELETE FROM xero_invoices WHERE xero_tenant_id = 'load'"))
    if name == "cold" and not paired:
        _flush_cache(cache_url)
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    before = _pg_stats()
    barrier = ctx.Barrier(args.procs + 2) if paired else None
    procs = [
        ctx.Process(
            target=_client_proc,
            args=(tenants, args.seconds, env, q, i, barrier, getattr(args, "warmup", 0), getattr(args, "rps", 0)),
        )
        for i in range(args.procs)
    ]
    procs.append(
        ctx.Process(target=_writer_proc, args=([t[0] for t in tenants], args.seconds, args.write_ms, q, barrier))
    )
    for p in procs:
        p.start()
    try:
        if barrier is not None:
            barrier.wait(180)
            if name == "cold":
                _flush_cache(cache_url)
            before = _pg_stats()
            if window:
                window("start")
            barrier.wait(180)
        results = [q.get(timeout=args.seconds + 180) for _ in procs]
        if window:
            window("end")
    finally:
        for p in procs:
            p.join(5)
            if p.is_alive():
                p.terminate()
                p.join()
    after = _pg_stats()
    clients = [r for r in results if "requests" in r]
    writes = sum(r.get("writes", 0) for r in results)
    total = sum(r["requests"] for r in clients)
    elapsed = max(r["elapsed"] for r in clients)
    lat: dict[str, list[float]] = {}
    for r in clients:
        for k, v in r["latency"].items():
            lat.setdefault(k, []).extend(v)

    def pct(v, p):
        v = sorted(v)
        return round(v[min(len(v) - 1, int(p * (len(v) - 1)))], 1)

    cache_tally: dict = {}
    for r in clients:
        for k, v in r["cache"].items():
            cache_tally[k] = round(cache_tally.get(k, 0) + v, 1)
    statuses: dict = {}
    for r in clients:
        for k, v in r["statuses"].items():
            statuses[str(k)] = statuses.get(str(k), 0) + v
    return {
        "scenario": name,
        "requests": total,
        "throughput_rps": round(total / elapsed, 1),
        "elapsed_seconds": elapsed,
        "offered_rps": getattr(args, "rps", 0) * args.procs or None,
        "unserved_offers": max(0, round(getattr(args, "rps", 0) * args.procs * args.seconds) - total),
        "writes_per_second": writes / args.seconds,
        "writes": writes,
        "statuses": statuses,
        "latency_ms": {
            k: {"n": len(v), "p50": pct(v, 0.5), "p95": pct(v, 0.95), "p99": pct(v, 0.99)}
            for k, v in sorted(lat.items())
        },
        "peak_pg_checkouts_per_reader": max(r["peak_checkouts"] for r in clients),
        "statements_total": sum(r["queries"] for r in clients),
        "statements_per_request": round(sum(r["queries"] for r in clients) / total, 2),
        "db_driver_ms_per_request": round(sum(r["query_seconds"] for r in clients) * 1000 / total, 2),
        "app_cpu_ms_per_request": round(sum(r["cpu_seconds"] for r in clients) * 1000 / total, 2),
        "pg_per_request": {k: round((after[k] - before[k]) / total, 1) for k in after},
        "cache": cache_tally,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tenants", type=int, default=6)
    ap.add_argument("--scale", type=int, default=3)
    ap.add_argument("--procs", type=int, default=4)
    ap.add_argument("--seconds", type=int, default=30)
    ap.add_argument("--write-ms", type=int, default=200)
    ap.add_argument("--scenarios", default="off,on,cold,outage", help="comma list; empty: only seed")
    ap.add_argument("--tenant-file", help="reuse tenants seeded earlier (JSON written by a previous run)")
    ap.add_argument("--json")
    args = ap.parse_args()

    from perf_cache_baseline import _guard, seed

    _guard()
    password = os.getenv("BE_CACHE_PASSWORD")
    if not password:
        sys.exit("Set BE_CACHE_PASSWORD (the be-cache-local password; scripts/run_be_cache.sh local).")
    cache_url = f"redis://:{password}@127.0.0.1:{os.getenv('BE_CACHE_LOCAL_PORT', '6390')}/0"
    if args.tenant_file and Path(args.tenant_file).exists():
        tenants = [tuple(t) for t in json.loads(Path(args.tenant_file).read_text())]
    else:
        tenants = []
        for i in range(args.tenants):
            org_id, email = seed(args.scale)
            tenants.append((str(org_id), email))
            print(f"seeded tenant {i + 1}/{args.tenants}", file=sys.stderr)
        if args.tenant_file:
            Path(args.tenant_file).write_text(json.dumps(tenants))
    tenants = [(uuid.UUID(o), e) for o, e in tenants]
    out = {
        "synthetic": True,
        "tenants": len(tenants),
        "scale": args.scale,
        "procs": args.procs,
        "seconds": args.seconds,
        "write_ms": args.write_ms,
        "scenarios": [],
    }
    for name in [s for s in args.scenarios.split(",") if s]:
        res = run_scenario(name, tenants, args, cache_url)
        out["scenarios"].append(res)
        print(json.dumps(res), file=sys.stderr)
    if args.json:
        Path(args.json).write_text(json.dumps(out, indent=2) + "\n")
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
