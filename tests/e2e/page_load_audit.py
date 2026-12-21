"""Collect paired navigation metrics from Chromium without changing test fixtures."""

import os
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from tests.e2e import sql_sweep
from tests.e2e.test_perf_budgets import REGISTRY, instrument_performance, metrics_db

SAMPLES: list[dict] = []
READINESS = Path(__file__).with_name("page_readiness.js").read_text(encoding="utf-8")
READINESS_INIT = (
    READINESS
    + """
if (self === top && location.protocol.startsWith('http')) {
    window.__bizeAudit = new Promise(resolve => {
        observeBizeReadiness(result => {
            if (result.ttu_status !== 'loading') resolve(result);
        });
    });
}
"""
)

METRICS = """async () => {
    const navigation = performance.getEntriesByType('navigation')[0];
    const resources = performance.getEntriesByType('resource');
    const lcp = await new Promise(resolve => {
        const observer = new PerformanceObserver(entries => {
            observer.disconnect();
            resolve(Math.round(entries.getEntries().at(-1).startTime));
        });
        observer.observe({ type: 'largest-contentful-paint', buffered: true });
        setTimeout(() => { observer.disconnect(); resolve(null); }, 150);
    });
    const sameOrigin = resources.filter(entry => new URL(entry.name).origin === location.origin);
    const largest = [...sameOrigin].sort((a, b) => b.transferSize - a.transferSize).slice(0, 5);
    return {
        ttfb_ms: Math.round(navigation.responseStart),
        lcp_ms: lcp,
        load_ms: Math.round(navigation.loadEventEnd),
        requests: sameOrigin.length + 1,
        transferred_bytes: navigation.transferSize + sameOrigin.reduce((sum, entry) => sum + entry.transferSize, 0),
        cached_resources: sameOrigin.filter(entry => !entry.transferSize && entry.decodedBodySize).length,
        largest: largest.map(entry => [new URL(entry.name).pathname, entry.transferSize]),
    };
}"""


def measure_page(browser, app_url, route, storage_state=None, *, label=None):
    if os.environ.get("PAGE_LOAD_AUDIT") != "1" and not sql_sweep.ENABLED:
        return
    label = label or route
    selected = os.environ.get("PAGE_LOAD_ROUTES", "").split()
    if selected and label not in selected:
        return
    if sql_sweep.ENABLED:
        # One tagged visit per page: the route handler that tags requests also disables the HTTP cache,
        # so the cold/warm timings below would be meaningless under it.
        record = sql_sweep.sweep_page(browser, app_url, route, storage_state, label=label)
        assert record["error"] is None, f"{label}: {record['error']}"
        assert record["status"] and record["status"] < 400, f"{label}: {record['status']}"
        assert record["final_path"].rstrip("/") == urlsplit(route).path.rstrip("/"), (
            f"{label} redirected away from the expected page"
        )
        return
    # State-dependent journeys can exercise the same route more than once in a session.
    first = 1 + max((row["sample"] for row in SAMPLES if row["route"] == label), default=-1)
    for sample in range(first, first + int(os.environ.get("PAGE_LOAD_SAMPLES", "5"))):
        with browser.new_context(
            base_url=app_url,
            ignore_https_errors=True,
            storage_state=storage_state,
            viewport={"width": 1440, "height": 900},
        ) as context:
            context.add_init_script(script=READINESS_INIT)
            page = context.new_page()
            for cache in ("cold", "warm"):
                if cache == "warm":
                    page.goto("about:blank")
                path = urlsplit(route).path
                start = REGISTRY.count("GET", path)
                response = page.goto(route)
                final_path = urlsplit(page.url).path
                assert response and response.ok, f"{label}: {response.status if response else 'no response'}"
                assert final_path.rstrip("/") == urlsplit(route).path.rstrip("/"), (
                    f"{label} redirected away from the expected page"
                )
                # The timestamp comes from the document itself, independent of Playwright
                # polling and of the existing network-idle resource accounting below.
                readiness = page.evaluate("window.__bizeAudit")
                page.wait_for_load_state("networkidle")
                metrics = page.evaluate(METRICS)
                query_samples = REGISTRY.since("GET", path, start)
                document_queries = query_samples[0]["queries"] if query_samples else None
                row = {
                    "route": label,
                    "sample": sample,
                    "cache": cache,
                    "document_queries": document_queries,
                    **metrics,
                    **readiness,
                }
                SAMPLES.append(row)
                if readiness["ttu_status"] != "ready":
                    print(f"{label} {cache} TTU {readiness}")


def audit_current_page(page, label, *, url=None):
    """Measure a page reached using the state built by an existing browser journey."""
    if os.environ.get("PAGE_LOAD_AUDIT") != "1" or sql_sweep.ENABLED:
        return
    target = url or page.url
    location = urlsplit(page.url)
    origin = f"{location.scheme}://{location.netloc}"
    with contextmanager(instrument_performance)():
        measure_page(page.context.browser, origin, target, page.context.storage_state(), label=label)


def save_page_load_run() -> None:
    if not SAMPLES:
        return
    run_id = metrics_db.record_page_load(SAMPLES, label=os.environ.get("PAGE_LOAD_LABEL"))
    print(f"\nPage load metrics recorded in run {run_id} ({len(SAMPLES)} samples)")
