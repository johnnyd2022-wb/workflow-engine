"""Performance budgets for core pages and API routes. Owned by the perf-guardrails skill.

Budgets live in .agents/perf/budgets.json; results are recorded to the `bize_dev` metrics
database (scripts/metrics_db.py: perf_runs / perf_results, keyed by commit, branch, MR and
pipeline) for scripts/perf_triage.py to fold into the priority checklist. Two tiers per
spec D2 (.agents/specs/playwright-e2e.md):

- **ceiling** breaches fail the test: they are generous enough that only a real
  regression trips them — an N+1 explosion, a hung query, a render stall.
- **budget** breaches WARN and are reported: wall-clock on a dev laptop is too noisy to
  fail on, and a flaky gate gets disabled within a month.
- **baseline** regressions fail the test, but only on `queries` and only on an MR in CI:
  the query count is deterministic, so exceeding the rolling median of recent main-branch
  runs by more than 25% / 2 statements is a real regression. The baseline is
  `metrics_db.perf_baseline()`: the last 20 main runs of this suite's own (suite, dataset,
  cache_state) partition, so a sweep or 10x run never mixes in.
  Timings are never gated against a baseline -- runner noise would make that gate flap.
  Locally the same finding is a warning, because a dev database holds different data.

In the CI perf jobs only (`PERF_PG_STAT_STATEMENTS=1`, their own `postgres:16` service started
with `shared_preload_libraries=pg_stat_statements`), the run also diffs `pg_stat_statements`
before and after and prints the busiest statements; `perf-pgss.json` is the job artifact. It
is advisory and never touches the shared local test server.

A failing test here does **not** block a merge. CI runs this file in the `mr_perf` and
`perf_baseline` jobs, and both are `allow_failure: true` (.gitlab-ci.yml), so every tier
above is advisory at the pipeline level: a red `mr_perf` shows as a warning on the MR.

What is measured, and why these measures:

- **backend_ms** — server-side, from Flask's request_started to request_finished inside
  the app process (the E2E server boots in-process, tests/e2e/conftest.py:app_url), so
  TLS handshakes and client scheduling never pollute the number. Median of 5 after a
  warmup request.
- **queries** — DB statements per request, counted by the central SQL profiler's
  request scope (app/observability/sql_profile.py). Fully deterministic: the runtime twin of .semgrep/rules/performance.yml's
  static N+1 rules. Max over samples, because a query count that varies across identical
  requests is itself a smell.
- **lcp_ms** — Chromium largest-contentful-paint, warm cache, median of 3 navigations.
  A local regression tripwire only; real-user LCP truth is the Faro RUM web-vitals
  stream (docs/observability-local-dev.md).
"""

from __future__ import annotations

import copy
import json
import os
import statistics
import sys
import threading
import time
import warnings
from pathlib import Path

import pytest
from sqlalchemy import inspect

from tests.e2e.conftest import csrf_headers

REPO_ROOT = Path(__file__).resolve().parents[2]
BUDGETS_FILE = REPO_ROOT / ".agents" / "perf" / "budgets.json"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import metrics_db  # noqa: E402

MIN_BASELINE_SAMPLES = 5  # main-branch runs needed before a baseline is trusted

pytestmark = [pytest.mark.e2e, pytest.mark.perf]

BUDGETS = json.loads(BUDGETS_FILE.read_text(encoding="utf-8"))

WARMUP = 1
API_SAMPLES = 5
PAGE_SAMPLES = 3

# Resolves after the last LCP entry the observer has seen; the timeout is settle time for
# late entries (SPA pages fetch data after `load` and may repaint their largest element).
_LCP_JS = """
() => new Promise(resolve => {
  let lcp = 0;
  new PerformanceObserver(list => {
    for (const entry of list.getEntries()) lcp = Math.max(lcp, entry.startTime);
  }).observe({type: 'largest-contentful-paint', buffered: true});
  setTimeout(() => resolve(Math.round(lcp)), 800);
})
"""


def _limits(route: str, kind: str, metric: str) -> dict:
    merged = dict(BUDGETS["defaults"][kind].get(metric, {}))
    merged.update(BUDGETS.get("overrides", {}).get(route, {}).get(metric, {}))
    return merged


def _api_entries() -> list[dict]:
    """Normalize measure.api into {route, method, body}.

    Most API routes are read-only and measured with a bare GET — the common case stays a
    plain route string. A route that only accepts a body (a POST-only solve/compute
    endpoint, for instance) can't be measured meaningfully with a bodyless GET, so it uses
    the object form {"route", "method", "body"} instead; `body` is sent as the JSON
    payload, the same shape a real caller would send.
    """
    entries = []
    for item in BUDGETS["measure"]["api"]:
        if isinstance(item, str):
            entries.append({"route": item, "method": "GET", "body": None})
        else:
            entries.append(
                {
                    "route": item["route"],
                    "method": item.get("method", "GET").upper(),
                    "body": item.get("body"),
                }
            )
    return entries


API_ENTRIES = _api_entries()


# --------------------------------------------------------------------------------------
# Instrumentation: per-request server duration + DB statement count
# --------------------------------------------------------------------------------------


class _Registry:
    """Samples keyed by (method, path), recorded inside the app process."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.samples: dict[tuple[str, str], list[dict]] = {}

    def record(self, method: str, path: str, ms: float, queries: int) -> None:
        with self.lock:
            self.samples.setdefault((method, path), []).append({"ms": ms, "queries": queries})

    def count(self, method: str, path: str) -> int:
        with self.lock:
            return len(self.samples.get((method, path), []))

    def since(self, method: str, path: str, start: int) -> list[dict]:
        with self.lock:
            return list(self.samples.get((method, path), [])[start:])


REGISTRY = _Registry()
RESULTS: list[dict] = []
PGSS_REPORT = REPO_ROOT / "perf-pgss.json"  # a CI artifact of mr_perf / perf_baseline


def _pgss_enabled() -> bool:
    """Only the CI perf jobs, whose own postgres:16 service preloads the extension (.gitlab-ci.yml)."""
    return os.environ.get("PERF_PG_STAT_STATEMENTS") == "1" and os.environ.get("GITLAB_CI") == "true"


def _pgss_snapshot(engine):
    """pg_stat_statements for this DB, or None (advisory: a failure here never fails the perf test)."""
    import sql_pgss

    try:
        sql_pgss.refuse_shared(engine.url.port or 5432)
        conn = engine.raw_connection()  # DBAPI cursor: the profiler's listeners never see these
        try:
            sql_pgss.ensure_extension(conn)
            conn.commit()
            return sql_pgss.snapshot(conn, engine.url.database)
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 -- advisory
        print(f"\npg_stat_statements unavailable: {exc}")
        return None


def _pgss_report(engine, before) -> None:
    import sql_pgss

    after = _pgss_snapshot(engine)
    if before is None or after is None:
        return
    rows = sql_pgss.diff(before, after)
    PGSS_REPORT.write_text(json.dumps({"database": engine.url.database, "statements": rows}, indent=1) + "\n")
    print(f"\npg_stat_statements: {len(rows)} statements; busiest by total execution time (advisory):")
    for r in rows[:15]:
        print(f"  {r['total_exec_time']:9.1f} ms  {r['calls']:6} calls  {r['query'][:100]!r}")


def instrument_performance():
    """Feed REGISTRY from the central SQL profiler (app/observability/sql_profile.py); report on teardown.

    The profiler owns the statement counting: its request scope opens on Flask's request_started
    signal, so this only times the request and reads the scope's count at request_finished --
    the same window the old private before_cursor_execute listener counted. The profiler is
    switched on here (``full`` unless $BIZE_SQL_PROFILE says otherwise) and restored after.
    Scopes live in a ContextVar per request thread, so concurrent requests on the threaded dev
    server cannot cross-count. Nested use (page_load_audit inside the session fixture) is safe:
    only the outermost call registers receivers and writes the report.
    """
    from flask import g, request, request_finished, request_started

    from app.core.db import engine
    from app.observability import sql_profile

    global _ACTIVE
    if _ACTIVE:
        yield REGISTRY
        return

    def _started(sender, **extra):
        g._perf_t0 = time.perf_counter()

    def _finished(sender, response, **extra):
        t0 = getattr(g, "_perf_t0", None)
        totals = sql_profile.request_totals()
        if t0 is None or totals is None:
            return
        ms = (time.perf_counter() - t0) * 1000.0
        REGISTRY.record(request.method, request.path, ms, totals[0])

    mode = sql_profile.resolve_mode("full")
    if mode == "off":
        mode = "counts"  # the perf tier needs counts; it cannot run with the profiler off
    _ACTIVE = True
    pgss_before = _pgss_snapshot(engine) if _pgss_enabled() else None
    with sql_profile.enabled(engine, mode):
        sql_profile.reset()
        request_started.connect(_started)
        request_finished.connect(_finished)
        try:
            yield REGISTRY
        finally:
            request_started.disconnect(_started)
            request_finished.disconnect(_finished)
            _ACTIVE = False
            profile = sql_profile.snapshot(reset=True)
            if _pgss_enabled():
                _pgss_report(engine, pgss_before)
            if RESULTS:
                destination = metrics_db.record_perf(RESULTS, sql_profile=profile)
                print(f"\nperf results recorded: {destination} ({len(RESULTS)} routes)")


_ACTIVE = False


# --------------------------------------------------------------------------------------
# Evaluation: ceiling blocks, budget warns (spec D2's two tiers)
# --------------------------------------------------------------------------------------


_BASELINE: dict | None = None


def _baseline() -> dict:
    """{(route, metric): (median, samples)} from main-branch history; {} if the DB is down."""
    global _BASELINE
    if _BASELINE is None:
        try:
            _BASELINE = metrics_db.perf_baseline()
        except metrics_db.MetricsDBUnavailableError:
            _BASELINE = {}
    return _BASELINE


def _baseline_regression(route: str, metrics: dict) -> str | None:
    median_samples = _baseline().get((route, "queries"))
    queries = metrics.get("queries")
    if queries is None or median_samples is None or median_samples[1] < MIN_BASELINE_SAMPLES:
        return None
    median = median_samples[0]
    if queries > max(median * 1.25, median + 2):
        return f"queries={queries:.0f} vs main baseline median {median:.0f} ({median_samples[1]} runs)"
    return None


def _evaluate(route: str, kind: str, metrics: dict) -> None:
    over_budget, over_ceiling = [], []
    for metric, value in metrics.items():
        if value is None:
            continue
        lim = _limits(route, kind, metric)
        if lim.get("ceiling") is not None and value > lim["ceiling"]:
            over_ceiling.append(f"{metric}={value:.0f} > ceiling {lim['ceiling']}")
        elif lim.get("budget") is not None and value > lim["budget"]:
            over_budget.append(f"{metric}={value:.0f} > budget {lim['budget']}")
    RESULTS.append(
        {
            "route": route,
            "kind": kind,
            "metrics": {k: (round(v, 1) if v is not None else None) for k, v in metrics.items()},
            "over_budget": over_budget,
            "over_ceiling": over_ceiling,
        }
    )
    if over_ceiling:
        pytest.fail(f"{route}: {'; '.join(over_ceiling)} — a ceiling breach is a real regression (blocking tier)")
    if over_budget:
        warnings.warn(f"{route} over budget (advisory, non-blocking): {'; '.join(over_budget)}", stacklevel=1)
    regression = _baseline_regression(route, metrics)
    # Gate MRs against main's median, never main against itself: a main run that adds
    # queries would otherwise fail every main pipeline until the median caught up, and
    # main_green would block every MR meanwhile. Main records; the MR run gates.
    gated = os.environ.get("GITLAB_CI") == "true" and not metrics_db.provenance()["is_main"]
    if regression and gated:
        pytest.fail(f"{route}: {regression} -- more queries than main; look for a new N+1")
    if regression:
        warnings.warn(f"{route}: {regression} (advisory locally and on main; blocking on MRs)", stacklevel=1)


# --------------------------------------------------------------------------------------
# Measurements
# --------------------------------------------------------------------------------------


def _snapshot(row) -> dict | None:
    if row is None:
        return None
    return {c.key: copy.deepcopy(getattr(row, c.key)) for c in inspect(type(row)).column_attrs}


def _restore(db, row, saved: dict | None) -> None:
    if row is None:
        return
    if saved is None:
        db.delete(row)
        return
    for key, value in saved.items():
        setattr(row, key, value)


@pytest.fixture(autouse=True)
def compliance_for_its_own_routes(request):
    """/compliant and its API answer 404 until the module is on. On for those routes only: it adds work to others."""
    params = request.node.callspec.params if hasattr(request.node, "callspec") else {}
    route = params["entry"]["route"] if "entry" in params else params.get("route", "")
    if "/compliant" not in route:
        yield
        return
    from app.core.db import db_session
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
    from app.features.compliant.service import ComplianceService

    org_id = request.getfixturevalue("e2e_user")["org_id"]
    db = db_session()
    subscriptions, service = FeatureSubscriptionRepository(db), ComplianceService(db)
    subscription, profile = _snapshot(subscriptions.get(org_id, "compliant")), _snapshot(service.get_profile(org_id))
    # The org is the whole session's: put both rows back exactly, even when switching the module on fails part-way.
    try:
        subscriptions.grant(org_id, "compliant")
        service.upsert_profile(org_id, {"enabled": True, "industry_module": "nz_alcohol"})
        db.commit()
        yield
    finally:
        db.rollback()
        _restore(db, subscriptions.get(org_id, "compliant"), subscription)
        _restore(db, service.get_profile(org_id), profile)
        db.commit()


@pytest.mark.parametrize("entry", API_ENTRIES, ids=lambda e: e["route"])
def test_api_perf_budget(perf_instrumentation, logged_in_page, entry):
    page = logged_in_page
    route, method, body = entry["route"], entry["method"], entry["body"]
    headers = csrf_headers(page) if method != "GET" else None
    start = REGISTRY.count(method, route)
    for _ in range(WARMUP + API_SAMPLES):
        if method == "GET":
            resp = page.request.get(route)
        else:
            resp = page.request.fetch(route, method=method, headers=headers, data=body)
        if resp.status >= 400:
            pytest.skip(
                f"{route} returned {resp.status} — not measurable as the logged-in user; "
                "route correctness belongs to the main E2E suite, not the perf tier"
            )
    samples = REGISTRY.since(method, route, start)[WARMUP:]
    assert samples, f"no server-side samples recorded for {route} — instrumentation is broken"
    _evaluate(
        route,
        "api",
        {
            "backend_ms": statistics.median(s["ms"] for s in samples),
            "queries": max(s["queries"] for s in samples),
        },
    )


@pytest.mark.parametrize("route", BUDGETS["measure"]["pages"])
def test_page_perf_budget(perf_instrumentation, logged_in_page, route):
    page = logged_in_page
    resp = page.goto(route)  # warmup: fills the browser cache and any server-side caches
    if resp is not None and resp.status >= 400:
        pytest.skip(
            f"{route} returned {resp.status} — not measurable as the logged-in user; "
            "route correctness belongs to the main E2E suite, not the perf tier"
        )
    start = REGISTRY.count("GET", route)
    lcps: list[int] = []
    for _ in range(PAGE_SAMPLES):
        page.goto(route, wait_until="load")
        lcp = page.evaluate(_LCP_JS)
        if lcp:
            lcps.append(lcp)
    samples = REGISTRY.since("GET", route, start)
    assert samples, f"no server-side samples recorded for {route} — instrumentation is broken"
    _evaluate(
        route,
        "page",
        {
            "backend_ms": statistics.median(s["ms"] for s in samples),
            "queries": max(s["queries"] for s in samples),
            "lcp_ms": statistics.median(lcps) if lcps else None,
        },
    )
