"""TTU contract tests in Chromium."""

import json
import re
from pathlib import Path

import pytest

from tests.e2e.page_load_audit import READINESS, READINESS_INIT
from tests.e2e.test_page_load_audit import APP_ROUTES, HUB_ROUTES, MAIN_PAGES, PUBLIC_PAGES

pytestmark = pytest.mark.e2e
CUSTOMS = "/compliant/nz-alcohol/customs"
DOCUMENT = """
<h1>Customs</h1>
<div data-excise-periods><button data-period>December</button></div>
<div data-excise-draft><p data-loading>Loading…</p></div>
<div data-customs-position></div>
"""
DRAFT = "document.querySelector('[data-excise-draft]').innerHTML='<div class=customs-entry-head>Entry</div>'"
POSITION = (
    "document.querySelector('[data-customs-position]').innerHTML='<div class=customs-position__facts>Total</div>'"
)


def test_registered_pages_match_the_documented_criteria(page):
    doc = Path(__file__).parents[2] / "docs" / "page-readiness.md"
    paths = re.findall(r"^\| `([^`]+)`", doc.read_text(encoding="utf-8"), re.MULTILINE)
    assert set(APP_ROUTES + HUB_ROUTES + PUBLIC_PAGES) <= set(paths)
    assert len(set(paths)) == len(paths)
    for path in paths:
        assert f'["{path}",' in READINESS
    for line in READINESS.splitlines():
        if line.startswith('    ["/'):
            path, targets, _ = json.loads(line.strip().rstrip(","))
            assert path in paths
            for selector in targets:
                page.evaluate("s => !!document.querySelector(s)", selector)


def test_main_pages_are_the_sidebar_landing_pages_and_have_rules():
    from app.ui.navigation import _HOME

    tabs = ("dashboard", "production", "compliance", "sales", "settings")
    assert MAIN_PAGES == [_HOME[tab] for tab in tabs]
    assert set(MAIN_PAGES) <= set(APP_ROUTES)
    for path in MAIN_PAGES:
        assert f'["{path}",' in READINESS


def serve(page, status=200, init=READINESS_INIT):
    def reply(route):
        if route.request.resource_type == "document":
            route.fulfill(
                content_type="text/html", body=DOCUMENT, headers={"Content-Security-Policy": "script-src 'self'"}
            )
        else:
            route.fulfill(status=status if route.request.url.endswith("/position") else 200, json={})

    page.route("**/*", reply)
    page.add_init_script(script=init)
    page.goto("https://ttu.invalid" + CUSTOMS)


def fetch(page, suffix):
    page.evaluate("s => fetch('/api/compliant/nz-alcohol/excise' + s).then(r => r.text())", suffix)


def test_waits_for_both_the_critical_responses_and_their_render(page):
    serve(page)
    fetch(page, "/periods")
    fetch(page, "")
    page.evaluate(DRAFT)
    page.evaluate(POSITION)
    # An optimistic render while the summary is still in flight is insufficient.
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    assert not page.evaluate("performance.getEntriesByName('bize:usable').length")
    page.evaluate("document.querySelector('[data-customs-position]').hidden=true")
    fetch(page, "/position")
    # The optional compliance overview is deliberately absent.
    rendered = page.evaluate("""async () => {
        await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
        document.querySelector('[data-customs-position]').hidden=false;
        return performance.now();
    }""")
    result = page.evaluate("window.__bizeAudit")
    assert result["ttu_status"] == "ready"
    assert result["ttu_ms"] >= round(rendered) >= result["ttu_data_ms"] > 0
    assert page.evaluate("performance.getEntriesByName('bize:usable').length") == 1


def test_result_inside_a_busy_region_waits_for_the_region(page):
    serve(page)
    page.evaluate("document.querySelector('[data-customs-position]').setAttribute('aria-busy', 'true')")
    for suffix in ("/periods", "", "/position"):
        fetch(page, suffix)
    page.evaluate(DRAFT)
    page.evaluate(POSITION)
    # The figures are in the DOM, but their region still says it is rendering (as Hub's main does).
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    assert not page.evaluate("performance.getEntriesByName('bize:usable').length")
    released = page.evaluate("""() => {
        document.querySelector('[data-customs-position]').setAttribute('aria-busy', 'false');
        return performance.now();
    }""")
    result = page.evaluate("window.__bizeAudit")
    assert result["ttu_status"] == "ready"
    assert result["ttu_ms"] >= round(released)


def test_critical_http_failure_does_not_become_a_fast_page(page):
    serve(page, status=503)
    fetch(page, "/position")
    result = page.evaluate("window.__bizeAudit")
    assert result["ttu_status"] == "error" and result["ttu_ms"] is None


def test_spinner_times_out_without_recording_success(page):
    serve(page, init=READINESS_INIT.replace("timeout = 15000", "timeout = 500"))
    for suffix in ("/position", "/periods", ""):
        fetch(page, suffix)
    result = page.evaluate("window.__bizeAudit")
    assert result["ttu_status"] == "timeout" and result["ttu_ms"] is None


def test_boosted_navigation_starts_a_new_measurement(logged_in_page):
    from tests.e2e.test_boosted_navigation import _BOOSTED_CLICK_JS

    page = logged_in_page
    page.add_init_script(
        script=READINESS
        + """
        window.readinessLog = [];
        observeBizeReadiness(sample => window.readinessLog.push(sample.ttu_status));
    """
    )
    page.goto("/core/dashboard")
    page.wait_for_function("window.readinessLog.includes('ready')")
    page.evaluate(_BOOSTED_CLICK_JS, "/core/inventory/view")
    page.wait_for_function("window.readinessLog.length >= 4", timeout=18000)
    assert page.evaluate("window.readinessLog") == ["loading", "ready", "loading", "ready"]
    assert page.evaluate("performance.getEntriesByName('bize:usable').length") == 2
