"""Opt-in paired browser navigation measurements on the seeded test app."""

import os
from uuid import UUID, uuid4

import pytest

from app.core.db import db_session
from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
from app.features.compliant.service import ComplianceService
from tests.e2e import sql_sweep
from tests.e2e.page_load_audit import measure_page
from tests.e2e.test_mobile_page_audit import (
    APP_PAGES,
    PUBLIC_PAGES,
    mobile_audit_subscription,  # noqa: F401
    mobile_detail_records,  # noqa: F401
)
from tests.e2e.test_perf_budgets import instrument_performance
from tests.e2e.test_process_wizard_flow import _create_process_with_step

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("PAGE_LOAD_AUDIT") != "1" and not sql_sweep.ENABLED,
        reason="set PAGE_LOAD_AUDIT=1 to collect browser metrics (or SQL_SWEEP=1: uv run workflow perf sweep)",
    ),
]
# The landing page of each main tab (Home, Production, Compliance, Sales, Settings).
# PAGE_LOAD_SCOPE=main measures only these; sub-pages wait for the UI refactor.
MAIN_PAGES = ["/core/dashboard", "/core", "/compliant", "/crm", "/core/settings"]
MAIN_ONLY = os.environ.get("PAGE_LOAD_SCOPE") == "main"
not_main = pytest.mark.skipif(MAIN_ONLY, reason="PAGE_LOAD_SCOPE=main measures the main tab landing pages only")
APP_ROUTES = [
    *APP_PAGES,
    "/core/costing/costs",
    "/core/costing/margins",
    "/core/costing/purchases",
    "/core/costing/rules",
    "/compliant/nz-alcohol/wine",
]
# Producer Hub index pages (!777). Detail pages need a second business's records; see the sweep report.
HUB_ROUTES = [
    "/hub",
    "/hub/offers",
    "/hub/offers/new",
    "/hub/events",
    "/hub/groups",
    "/hub/members",
    "/hub/messages",
    "/hub/notifications",
    "/hub/stories",
    "/hub/profile",
]

DATASET_TABLES = ("processes", "executions", "inventory_items", "entity_events", "xero_invoices")


def _count_dataset_rows(org_id) -> dict[str, int]:
    from sqlalchemy import text

    db = db_session()
    try:
        return {
            table: db.execute(text(f"SELECT count(*) FROM {table} WHERE org_id = :o"), {"o": org_id}).scalar()  # noqa: S608 -- fixed table names
            for table in DATASET_TABLES
        }
    finally:
        db_session.remove()


@pytest.fixture(scope="module", autouse=True)
def page_audit_server_metrics(app_url):
    if os.environ.get("E2E_BASE_URL"):
        yield
    else:
        yield from instrument_performance()


@pytest.fixture(scope="module", autouse=True)
def sql_sweep_run(page_audit_server_metrics, e2e_user, request):
    """SQL_SWEEP=1: grow the org for the chosen dataset, collect every request's scope, write the results.

    The api suite runs here at module teardown, not as a test: pytest-randomly shuffles tests, and the replay
    must come after every page has been visited (it replays what they fired) and must not share their collector.
    """
    dataset = os.environ.get("SQL_SWEEP_DATASET" if sql_sweep.ENABLED else "PAGE_LOAD_DATASET", "fixture")
    if os.environ.get("E2E_BASE_URL") and (sql_sweep.ENABLED or dataset == "10x"):
        pytest.fail("SQL sweeps and seeded browser audits require the in-process app")
    org_id = UUID(e2e_user["org_id"])
    if dataset == "10x":
        from scripts.perf_cache_baseline import seed_rows

        seed_rows(db_session(), org_id, 10)
        db_session.remove()
    if not sql_sweep.ENABLED:
        yield
        return
    from app.app import app
    from scripts.sql_sweep import page_routes

    sql_sweep.STATE.rules = page_routes(app)
    if "pages" in sql_sweep.suites():
        sql_sweep.STATE.start("pages")
    yield
    # Counted after the pages ran, not at setup: the page fixtures create the org's processes, executions, stock
    # and contracts, so a setup-time count reads all zeros for the fixture dataset. The pages collector closes
    # first, so these counts are not part of its SQL.
    sql_sweep.STATE.finish()
    sql_sweep.STATE.dataset_rows = _count_dataset_rows(org_id)
    if "api" in sql_sweep.suites():
        _replay_discovered_apis(
            request.getfixturevalue("browser"),
            request.getfixturevalue("app_url"),
            request.getfixturevalue("storage_state_path"),
        )
    out = os.environ.get("SQL_SWEEP_OUT")
    if out:
        for path in sql_sweep.STATE.write(out):
            print(f"\nSQL sweep results: {path}")


@not_main
@pytest.mark.parametrize("route", PUBLIC_PAGES)
def test_public_page_load(browser, app_url, route):
    measure_page(browser, app_url, route)


@pytest.fixture(scope="module")
def costing_access(e2e_user):
    db = db_session()
    org_id = e2e_user["org_id"]
    FeatureSubscriptionRepository(db).grant(org_id, "costing")
    service = ComplianceService(db)
    before = service.get_profile(org_id)
    saved = None if before is None else {"enabled": before.enabled, "settings": dict(before.settings or {})}
    # Exercise the wine workspace as well as NP3, instead of timing a disabled-module notice.
    # Keep the profile's other settings, and put it back afterwards for later e2e modules.
    settings = {**(saved or {}).get("settings", {}), "alcohol_product_types": ["wine", "spirits"]}
    service.upsert_profile(org_id, {"enabled": True, "settings": settings})
    db.commit()
    yield
    if saved is None:
        profile = service.get_profile(org_id)
        if profile is not None:
            db.delete(profile)
    else:
        service.upsert_profile(org_id, saved)
    db.commit()


@pytest.mark.parametrize("route", MAIN_PAGES if MAIN_ONLY else APP_ROUTES)
def test_app_page_load(browser, app_url, storage_state_path, costing_access, route):
    # Notifications always passes a source. A bare visit only displays a validation error.
    target = f"{route}?source_entity_id={uuid4()}" if route == "/core/cases/new" else route
    measure_page(browser, app_url, target, storage_state_path, label=route)


@not_main
@pytest.mark.parametrize(
    ("label", "index", "suffix"),
    [
        ("/crm/customers/<contact_id>", 0, ""),
        ("/core/cases/<case_id>", 1, ""),
        ("/core/contracts/<order_id>", 2, ""),
        ("/core/contracts/<order_id>/portal-sharing", 2, "/portal-sharing"),
        ("/invite/<token>", 6, ""),
    ],
)
def test_seeded_detail_page_load(browser, app_url, storage_state_path, mobile_detail_records, label, index, suffix):  # noqa: F811
    prefix = label.split("<", 1)[0]
    state = None if prefix == "/invite/" else storage_state_path
    measure_page(browser, app_url, f"{prefix}{mobile_detail_records[index]}{suffix}", state, label=label)


@not_main
@pytest.mark.parametrize(
    ("label", "path"),
    [
        ("/compliant/nz-alcohol/customs/records/<control_id>", "/compliant/nz-alcohol/customs/records/product-mapping"),
        ("/compliant/nz-alcohol/np3-audit/check/<control_id>", "/compliant/nz-alcohol/np3-audit/check/recall-policy"),
    ],
)
def test_compliance_control_page_load(browser, app_url, storage_state_path, label, path):
    measure_page(browser, app_url, path, storage_state_path, label=label)


@not_main
def test_record_page_load(browser, app_url, storage_state_path, mobile_detail_records):  # noqa: F811
    _, _, _, execution, step, inventory, _ = mobile_detail_records
    measure_page(
        browser,
        app_url,
        f"/core/executions/{execution}/steps/{step}/record",
        storage_state_path,
        label="/core/executions/<execution_id>/steps/<step_id>/record",
    )
    measure_page(
        browser,
        app_url,
        f"/core/inventory/dispose/confirm?inventory_item_id={inventory}&quantity_wasted=1",
        storage_state_path,
        label="/core/inventory/dispose/confirm",
    )


@not_main
def test_wizard_page_load(browser, app_url, storage_state_path):
    routes = {
        f"/core/flows/create/{step}": ""
        for step in ("step-name", "inputs", "outputs", "evidence-and-prompts", "summary", "next-steps")
    }
    routes["/core/flows/batches/start"] = "&draft=1&step_id={step_id}"
    selected = os.environ.get("PAGE_LOAD_ROUTES", "").split()
    if selected and not set(selected) & routes.keys():
        return
    with browser.new_context(base_url=app_url, ignore_https_errors=True, storage_state=storage_state_path) as context:
        page = context.new_page()
        page.goto("/core/flows")
        process_id, step_id = _create_process_with_step(page, "Page audit workflow")
    for path, suffix in routes.items():
        measure_page(
            browser,
            app_url,
            f"{path}?id={process_id}" + suffix.format(step_id=step_id),
            storage_state_path,
            label=path,
        )


@pytest.fixture(scope="module")
def hub_access(e2e_user):
    db = db_session()
    FeatureSubscriptionRepository(db).grant(e2e_user["org_id"], "hub")
    db.commit()


@not_main
@pytest.mark.parametrize("route", HUB_ROUTES)
def test_hub_page_load(browser, app_url, storage_state_path, hub_access, route):
    measure_page(browser, app_url, route, storage_state_path)


def _replay_discovered_apis(browser, app_url, storage_state_path):
    """The api suite: every GET the pages fired plus budgets.json's GETs, under its own collector."""
    from tests.e2e.test_perf_budgets import API_ENTRIES

    sql_sweep.STATE.start("api")
    urls, writes = sql_sweep.discovered_api_urls([e["route"] for e in API_ENTRIES if e["method"] == "GET"])
    sql_sweep.STATE.not_replayed = writes
    assert urls, "the pages suite discovered no GET requests to replay"
    with browser.new_context(base_url=app_url, ignore_https_errors=True, storage_state=storage_state_path) as context:
        sql_sweep.replay_api(context, urls)
    sql_sweep.STATE.finish()
