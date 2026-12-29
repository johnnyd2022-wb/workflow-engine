"""Closing an open compliance record from each page that lists them (SCOUT-20261226). It stays on the page, saying who
closed it, when and why; someone who can only read is never offered it."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

import pytest
from playwright.sync_api import expect

from app.core.db.models.user import User, UserRole
from tests.test_compliance_record_state import _customs, _log, client, many_customs  # noqa: F401
from tests.test_compliant_routes import flask_app  # noqa: F401

pytestmark = pytest.mark.e2e
HOST = "closing.test"
NP3_PAGE = "/compliant/nz-alcohol/np3-audit/check/maintenance"
CUSTOMS_PAGE = "/compliant/nz-alcohol/customs/records/record-retention"


@pytest.fixture
def visit(browser, client, db):
    who = db.query(User).filter(User.org_id == client.org_id).one()
    who.first_name, who.last_name = "Ana", "Smith"
    db.commit()
    page = browser.new_page(viewport={"width": 390, "height": 844})

    def proxy(route):
        request = route.request
        url = urlsplit(request.url)
        if url.netloc != HOST:
            route.abort()
            return
        response = client.open(
            url.path + (f"?{url.query}" if url.query else ""),
            method=request.method,
            data=request.post_data,
            headers={k: v for k, v in request.headers.items() if k in ("content-type", "idempotency-key")},
        )
        route.fulfill(status=response.status_code, body=response.data, headers={"Content-Type": response.content_type})

    page.route("**/*", proxy)

    def go(path):
        page.goto(f"https://{HOST}{path}")
        return page

    yield go
    page.close()


def test_a_follow_up_on_a_food_check(visit, client):
    _log(client, "action-required")
    page = visit(NP3_PAGE)
    entry = page.locator(".np3-entry").first
    expect(entry).to_contain_text("Follow-up open")
    entry.get_by_text("Close this follow-up").click()
    entry.get_by_label("What was done").fill("Seal replaced")
    entry.get_by_role("button", name="Close follow-up").click()
    expect(page.locator(".np3-entry").first).to_contain_text("Follow-up closed")
    expect(page.locator(".np3-entry__closed").first).to_contain_text("by Ana Smith: Seal replaced")


def test_a_failed_customs_record(visit, client):
    _customs(client, status="failed")
    page = visit(CUSTOMS_PAGE)
    row = page.locator(".customs-rec-row").first
    expect(row).to_contain_text("Failed")
    row.get_by_text("Close this record").click()
    row.get_by_label("What was done").fill("Backup moved to NZ")
    row.get_by_role("button", name="Close record").click()
    expect(page.locator(".customs-rec-row").first).to_contain_text("by Ana Smith: Backup moved to NZ")
    expect(page.get_by_text("Close this record")).to_have_count(0)


def test_an_old_open_customs_record_is_never_out_of_reach(visit, client, db):
    """CUSTOMS-HISTORY-200: 200 newer records of any check hid it, though the check still asked for attention."""
    _customs(client, status="open", title="Offshore backup")
    many_customs(client, db, 200)
    many_customs(client, db, 60, control="record-retention", start=300)
    page = visit("/compliant/nz-alcohol/customs/records")
    expect(page.locator("[data-records-summary]")).to_contain_text("261 records kept")
    check = page.locator("[data-control-id='record-retention']")
    expect(check).to_contain_text("Latest: record-retention 59")

    page = visit(CUSTOMS_PAGE)
    expect(page.locator(".customs-rec-facts")).to_contain_text("61 records")
    history = page.locator("[data-records-history] .customs-rec-row")
    expect(history).to_have_count(50)
    expect(page.get_by_text("Showing 50 of 61 records.")).to_be_visible()
    waiting = page.locator("[data-records-outstanding]")
    expect(waiting).to_contain_text("Offshore backup")

    page.get_by_role("button", name="Show older records").click()
    expect(page.get_by_text("Showing 61 of 61 records.")).to_be_visible()
    expect(page.get_by_role("button", name="Show older records")).to_be_hidden()
    expect(history).to_have_count(60)
    expect(history.last).to_contain_text("record-retention 0")
    expect(page.get_by_text("Offshore backup")).to_have_count(1)  # not listed twice
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")

    waiting.get_by_text("Close this record").click()
    waiting.get_by_label("What was done").fill("Moved to NZ")
    waiting.get_by_role("button", name="Close record").click()
    expect(waiting).to_have_count(0)
    page.get_by_role("button", name="Show older records").click()
    expect(history.last).to_contain_text("by Ana Smith: Moved to NZ")


@pytest.fixture
def roll_back(client, db, monkeypatch):  # noqa: F811
    """Switches to the server from before checks loaded one at a time: it ignores what the page asks for."""
    from flask import jsonify

    from app.features.compliant.service import ComplianceService

    def old():
        service = ComplianceService(db)
        records = service.serialised_records(service.records(client.org_id, "customs-alcohol"))
        return jsonify({"records": records[:200], "total_count": len(records)})

    return lambda: monkeypatch.setitem(client.application.view_functions, "compliant.compliant_api.list_records", old)


def _open_dispatch(client, db):  # noqa: F811
    from app.features.compliant.models import ComplianceRecord

    other = db.get(ComplianceRecord, UUID(_customs(client, status="open", title="Dispatch")))
    other.control_id = "movement-evidence"
    db.commit()


@pytest.mark.parametrize("when", ["opening the page", "asking for older records", "after closing one"])
def test_an_older_server_never_lists_another_checks_records_here(visit, client, db, roll_back, when):  # noqa: F811
    """Codex on !1091: during a rollback the server ignores the check asked for, so another's could be closed here."""
    many_customs(client, db, 60, control="record-retention")
    _customs(client, status="open", title="Offshore backup")
    _open_dispatch(client, db)
    if when == "opening the page":
        roll_back()
    page = visit(CUSTOMS_PAGE)
    offshore = page.locator(".customs-rec-row", has_text="Offshore backup")
    expect(offshore).to_have_count(1)
    if when == "asking for older records":
        roll_back()
        page.get_by_role("button", name="Show older records").click()
    if when == "after closing one":
        roll_back()
        offshore.get_by_text("Close this record").click()
        offshore.get_by_label("What was done").fill("Moved to NZ")
        offshore.get_by_role("button", name="Close record").click()
        expect(offshore).to_contain_text("Moved to NZ")
    expect(page.get_by_text("biz-e is being updated")).to_be_visible()
    expect(page.get_by_text("Dispatch")).to_have_count(0)
    expect(offshore).to_have_count(1)
    if when != "asking for older records":  # that page was loaded whole, so its own counts still stand
        expect(page.locator(".customs-rec-facts")).not_to_contain_text("Records")


def test_the_list_of_checks_does_not_call_an_unknown_count_none(visit, client, db, roll_back):  # noqa: F811
    """Codex on !1091: with an older server's answer it said 0 records for checks that had some."""
    _customs(client, title="Backup")
    _open_dispatch(client, db)
    roll_back()
    page = visit("/compliant/nz-alcohol/customs/records")
    expect(page.get_by_text("biz-e is being updated")).to_be_visible()
    expect(page.locator("[data-records-summary]")).to_contain_text("checks have current proof")
    expect(page.locator("[data-records-summary]")).not_to_contain_text("kept")
    checks = page.locator("[data-records-checks]")
    expect(checks.locator("[data-control-id='record-retention']")).to_be_visible()
    for wrong in ("0 records", "Automatic", "Nothing recorded yet", "Latest:"):
        expect(checks).not_to_contain_text(wrong)


def test_a_reported_wine_problem(visit, client):
    settings = {"food_control_programme": "np3", "alcohol_product_types": ["wine"]}
    assert client.put("/api/compliant/profile", json={"enabled": True, "settings": settings}).status_code == 200
    problem = {"kind": "critical", "description": "Glass in a bottle"}
    assert client.post("/api/compliant/wine/problems", json=problem).status_code == 201
    page = visit("/compliant/nz-alcohol/wine")
    row = page.locator(".wine-row").filter(has_text="Glass in a bottle")
    row.get_by_role("button", name="Close", exact=True).click()
    dialog = page.locator('[data-dialog="close"]')
    expect(dialog).to_contain_text("Glass in a bottle")
    dialog.get_by_label("What was done").fill("Told MPI, stock destroyed")
    dialog.get_by_role("button", name="Close record").click()
    expect(page.locator("[data-checklist]")).to_contain_text("by Ana Smith: Told MPI, stock destroyed")


def test_an_auditor_sees_it_is_open_but_is_not_offered_to_close_it(visit, client, db):
    _log(client, "action-required")
    _customs(client, status="open")
    who = db.query(User).filter(User.org_id == client.org_id).one()
    who.role, who.access_expires_at = UserRole.AUDITOR, datetime.now(UTC) + timedelta(days=5)
    db.commit()
    page = visit(NP3_PAGE)
    expect(page.locator(".np3-entry").first).to_contain_text("Follow-up open")
    expect(page.get_by_text("Close this follow-up")).to_have_count(0)
    page = visit(CUSTOMS_PAGE)
    expect(page.locator(".customs-rec-row").first).to_contain_text("Open")
    expect(page.get_by_text("Close this record")).to_have_count(0)
