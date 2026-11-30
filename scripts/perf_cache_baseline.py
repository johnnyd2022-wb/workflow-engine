#!/usr/bin/env python3
"""Baseline (and before/after) measurements for the be-cache work (wb PERF-CACHE).

SYNTHETIC DATA. This seeds one tenant in a PRIVATE test database, scaled from the real
Whistlebird Ltd tenant's row counts in the shared test DB (2026-11-30: 90 executions, 467 stock
lots, 417 Xero invoices, 3,032 events, 19 tasks) times ``--scale``, and times the endpoints Home
loads through Flask's test client. What it measures, per endpoint:

- wall p50/p95/p99 (ms) over ``--runs`` requests after one warm-up, in one process, one thread;
- statements per request and time inside the DB driver (before/after_cursor_execute);
- application CPU (``time.process_time``) per request -- the Python side; Postgres CPU is not
  counted, it is a separate process;
- response bytes.

Limits (say these whenever the numbers are quoted): no network between app and DB (both on one
host), no TLS, no gunicorn, no concurrency, a warm Postgres buffer cache, synthetic event/invoice
shapes. It tells you which section of a request is expensive and how much a cache hit saves; it
does not tell you production latency.

It refuses to run unless ``PYTEST_XDIST_WORKER`` names a private DB (config_loader appends it to
the test DB name): it creates rows and must never touch the shared ``workflow-engine-test``.

    PYTEST_XDIST_WORKER=cache env -u ENVIRONMENT uv run python scripts/perf_cache_baseline.py --scale 10
    ... --sections            per-section timing of /api/core/dashboard/summary
    ... --json out.json       machine-readable results
"""

from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

ENDPOINTS = [
    "/api/core/dashboard/summary?window_days=30",
    "/api/core/system-findings",
    "/api/core/attention",
    "/api/core/getting-started",
    "/api/core/changes",
    "/api/core/metrics",
]

PASSWORD = "perf-cache-pw-1!"  # synthetic login for the synthetic tenant, private DB only

# Whistlebird Ltd, shared test DB, 2026-11-30 (read-only counts).
BASE_COUNTS = {"executions": 90, "inventory": 467, "invoices": 417, "events": 3032, "tasks": 19, "processes": 7}


def _guard() -> None:
    worker = os.getenv("PYTEST_XDIST_WORKER", "").strip()
    if not worker:
        sys.exit(
            "Refusing to run: set PYTEST_XDIST_WORKER=<x> so this uses workflow-engine-test_<x>, never the shared DB."
        )
    if os.getenv("ENVIRONMENT", "local") not in ("local", "test"):
        sys.exit("Refusing to run outside the local/test environment.")


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


class QueryMeter:
    def __init__(self, engine):
        from sqlalchemy import event

        self.count = 0
        self.seconds = 0.0
        self._starts: list[float] = []
        event.listen(engine, "before_cursor_execute", self._before)
        event.listen(engine, "after_cursor_execute", self._after)

    def _before(self, *args, **kwargs):
        self._starts.append(time.perf_counter())

    def _after(self, *args, **kwargs):
        self.count += 1
        if self._starts:
            self.seconds += time.perf_counter() - self._starts.pop()

    def reset(self):
        self.count, self.seconds, self._starts = 0, 0.0, []


def seed(scale: int) -> tuple[uuid.UUID, str]:
    """One synthetic tenant. Returns (org_id, login email)."""
    from app.core.db import db_session
    from app.core.db.models.user import UserRole
    from app.core.db.repositories.organisation_repo import OrganisationRepository
    from app.core.db.repositories.user_repo import UserRepository
    from app.core.security.auth_service import AuthService

    db = db_session()
    org = OrganisationRepository(db).create_org(f"Perf Cache Synthetic x{scale} {uuid.uuid4().hex[:6]}")
    org_id = org.id
    email = f"perf-cache-{uuid.uuid4().hex[:8]}@example.test"
    UserRepository(db).create_user(
        org_id=org_id,
        email=email,
        password_hash=AuthService.hash_password(PASSWORD),
        role=UserRole.ADMIN,
        is_active=True,
    )
    db.commit()
    seed_rows(db, org_id, scale)
    db_session.remove()
    return org_id, email


def seed_rows(db, org_id: uuid.UUID, scale: int) -> dict[str, int]:
    """Add ``scale`` x the Whistlebird row counts to an existing org; returns the counts added.

    Split out of ``seed()`` so the SQL sweep (scripts/sql_sweep.py) can grow the org its browser is
    signed in to. Same rows, same seed, same ratios.
    """
    from sqlalchemy import text

    from app.core.db.repositories.inventory_repo import InventoryRepository
    from app.core.db.repositories.process_repo import ProcessRepository

    rng = random.Random(20261130)
    now = datetime.now(UTC)
    procs = [
        ProcessRepository(db).create_process(org_id=org_id, name=f"Process {i}", description="", is_draft=False).id
        for i in range(BASE_COUNTS["processes"])
    ]
    db.commit()
    statuses = ["completed"] * 8 + ["in_progress", "pending"]
    rows = []
    for _ in range(BASE_COUNTS["executions"] * scale):
        started = now - timedelta(days=rng.uniform(0, 180))
        st = rng.choice(statuses)
        rows.append(
            {
                "id": uuid.uuid4(),
                "org": org_id,
                "p": rng.choice(procs),
                "s": st.upper(),
                "st": started,
                "ct": started + timedelta(hours=rng.uniform(1, 72)) if st == "completed" else None,
            }
        )
    db.execute(
        text(
            "INSERT INTO executions (id, org_id, process_id, status, started_at, completed_at, created_at, updated_at) "
            "VALUES (:id, :org, :p, CAST(:s AS execution_status), :st, :ct, :st, COALESCE(:ct, :st))"
        ),
        rows,
    )
    db.commit()
    repo = InventoryRepository(db)
    for i in range(BASE_COUNTS["inventory"] * scale):
        kind = rng.choice(["raw_material"] * 6 + ["final_product"] * 3 + ["work_in_progress"])
        expiry = (date.today() + timedelta(days=rng.randint(-30, 400))) if kind == "raw_material" else None
        repo.create_inventory_item(
            org_id=org_id,
            name=f"Lot {i}",
            quantity=str(rng.randint(0, 500)),
            unit="kg",
            inventory_type=kind,
            expiry_date=expiry,
            commit=False,
        )
    db.commit()
    seq0 = db.execute(text("SELECT COALESCE(MAX(seq),0) FROM entity_events WHERE org_id=:o"), {"o": org_id}).scalar()
    types = [
        ("inventory_item.updated", "inventory_item"),
        ("inventory_item.quantity_adjusted", "inventory_item"),
        ("execution.started", "execution"),
        ("execution.completed", "execution"),
        ("execution_step.completed", "execution_step"),
        ("process.updated", "process"),
        ("user.login", "user"),
    ]
    n_events = BASE_COUNTS["events"] * scale
    stamps = sorted(now - timedelta(days=rng.uniform(0, 365)) for _ in range(n_events))
    ev = []
    for i, ts in enumerate(stamps):
        et, ent = rng.choice(types)
        ev.append(
            {
                "org": org_id,
                "et": et,
                "ent": ent,
                "eid": uuid.uuid4(),
                "payload": json.dumps({"id": str(uuid.uuid4()), "name": f"thing {i}"}),
                "ts": ts,
                "seq": seq0 + i + 1,
            }
        )
    db.execute(
        text(
            "INSERT INTO entity_events (org_id, event_type, entity_type, entity_id, actor_type, payload, created_at, seq) "
            "VALUES (:org, :et, :ent, :eid, 'user', CAST(:payload AS jsonb), :ts, :seq)"
        ),
        ev,
    )
    tenant = f"tenant-{uuid.uuid4().hex[:8]}"
    inv = []
    for i in range(BASE_COUNTS["invoices"] * scale):
        d = date.today() - timedelta(days=rng.randint(0, 400))
        total = round(rng.uniform(20, 2000), 2)
        paid = rng.random() < 0.8
        inv.append(
            {
                "id": uuid.uuid4(),
                "org": org_id,
                "xid": uuid.uuid4().hex,
                "tid": tenant,
                "num": f"INV-{i}",
                "status": "PAID" if paid else "AUTHORISED",
                "sub": round(total / 1.15, 2),
                "tax": round(total - total / 1.15, 2),
                "total": total,
                "due": 0 if paid else total,
                "paid": total if paid else 0,
                "d": d,
            }
        )
    db.execute(
        text(
            "INSERT INTO xero_invoices (id, org_id, xero_invoice_id, xero_tenant_id, invoice_number, invoice_type, status, "
            "sub_total, total_tax, total, amount_due, amount_paid, currency_code, date, due_date, created_at, updated_at) "
            "VALUES (:id, :org, :xid, :tid, :num, 'ACCREC', :status, :sub, :tax, :total, :due, :paid, 'NZD', :d, :d, now(), now())"
        ),
        inv,
    )
    db.commit()
    return {name: count * scale for name, count in BASE_COUNTS.items()}


@contextmanager
def section_timer(sections: dict[str, list[float]]):
    """Wrap the summary's building blocks so each request's time splits by section."""
    import app.features.compliance_checks.system_findings_cache as sfc
    import app.features.compliance_checks.system_status as ss
    import app.features.crm.services.home_sales as hs
    import app.features.dashboard.routes.dashboard_routes as dr
    import app.features.planning.dashboard_service as pds
    from app.features.crm.services.crm_service import CRMService

    targets = [
        (sfc, "get_check_results", "compliance.check_results"),
        (ss, "build_system_status_payload", "compliance.system_status"),
        (dr, "_dashboard_operations_summaries", "operations.counts"),
        (dr, "_dashboard_event_log_period", "audit_log (x2)"),
        (dr, "_dashboard_compliant_workspace_summary", "compliant_workspace"),
        (dr, "_attention_items", "attention"),
        (dr, "_dashboard_event_counts_by_day", "series.events"),
        (dr, "_dashboard_execution_counts_by_day", "series.executions (x2)"),
        (CRMService, "get_dashboard_overview", "sales.overview"),
        (CRMService, "daily_sales_for_period", "sales.daily_mtd"),
        (CRMService, "get_traceability_config", "sales.config"),
        (pds, "today_work", "planning.today_work"),
        (hs, "home_sales_figures", "sales.home_sales_figures (cached root)"),
    ]
    originals = []
    for owner, name, label in targets:
        orig = getattr(owner, name)
        originals.append((owner, name, orig))

        def wrap(*a, __orig=orig, __label=label, **kw):
            t0 = time.perf_counter()
            try:
                return __orig(*a, **kw)
            finally:
                sections.setdefault(__label, []).append((time.perf_counter() - t0) * 1000)

        setattr(owner, name, wrap)
    try:
        yield
    finally:
        for owner, name, orig in originals:
            setattr(owner, name, orig)


def measure(client, meter, url: str, runs: int) -> dict:
    client.get(url)  # warm-up
    walls, cpus, qcounts, qms, sizes, statuses = [], [], [], [], [], set()
    for _ in range(runs):
        meter.reset()
        c0, t0 = time.process_time(), time.perf_counter()
        resp = client.get(url)
        walls.append((time.perf_counter() - t0) * 1000)
        cpus.append((time.process_time() - c0) * 1000)
        qcounts.append(meter.count)
        qms.append(meter.seconds * 1000)
        sizes.append(len(resp.data))
        statuses.add(resp.status_code)
    return {
        "url": url,
        "status": sorted(statuses),
        "runs": runs,
        "p50_ms": round(statistics.median(walls), 1),
        "p95_ms": round(pct(walls, 0.95), 1),
        "p99_ms": round(pct(walls, 0.99), 1),
        "cpu_p50_ms": round(statistics.median(cpus), 1),
        "queries": max(qcounts),
        "query_ms_p50": round(statistics.median(qms), 1),
        "bytes": max(sizes),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--scale", type=int, default=1)
    ap.add_argument("--runs", type=int, default=30)
    ap.add_argument("--sections", action="store_true")
    ap.add_argument("--org-id", help="reuse an org seeded earlier (needs --email)")
    ap.add_argument("--email")
    ap.add_argument("--cache", choices=["off", "on"], default=None, help="force [cache] enabled for this run")
    ap.add_argument("--json")
    args = ap.parse_args()
    _guard()
    if args.cache:
        os.environ["BIZE_CACHE_ENABLED"] = "1" if args.cache == "on" else "0"

    from app.api.app_factory import create_app
    from app.core.db import engine

    if args.org_id:
        org_id, email = uuid.UUID(args.org_id), args.email
    else:
        t0 = time.perf_counter()
        org_id, email = seed(args.scale)
        print(f"seeded org {org_id} (x{args.scale}) in {time.perf_counter() - t0:.1f}s; email {email}", file=sys.stderr)

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    client = app.test_client()
    client.environ_base["wsgi.url_scheme"] = "https"
    client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    r = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    if r.status_code != 200:
        print(f"login failed: {r.status_code} {r.data[:200]!r}", file=sys.stderr)
        return 1
    meter = QueryMeter(engine)
    results = {"org_id": str(org_id), "email": email, "scale": args.scale, "synthetic": True, "endpoints": []}
    for url in ENDPOINTS:
        results["endpoints"].append(measure(client, meter, url, args.runs))
    if args.sections:
        sections: dict[str, list[float]] = {}
        with section_timer(sections):
            measure(client, meter, ENDPOINTS[0], args.runs)
        # Mean ms per request (a section called twice per request counts both calls); the
        # warm-up request is included, hence runs + 1.
        results["summary_sections_ms_mean"] = {
            k: round(sum(v) / (args.runs + 1), 2) for k, v in sorted(sections.items(), key=lambda kv: -sum(kv[1]))
        }
    from app.core.cache import metrics as cache_metrics

    results["cache"] = os.getenv("BIZE_CACHE_ENABLED", "(ini)")
    results["cache_metrics"] = cache_metrics.snapshot()
    print(json.dumps(results, indent=2))
    if args.json:
        Path(args.json).write_text(json.dumps(results, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
