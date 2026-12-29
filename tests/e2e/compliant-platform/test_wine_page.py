"""Compliance -> Wine in a real browser (docs/wine-compliance-plan.md, W1b).

Switching wine on puts a Wine tab in the food-safety slot, the page renders without script or
Alpine errors, and the plan dialog saves the small-winemaker exemption and shows its meter.
"""

from __future__ import annotations

import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import csrf_headers

pytestmark = pytest.mark.e2e


def _switch_on_wine(page: Page) -> None:
    page.goto("/compliant/nz-alcohol")
    response = page.request.put(
        "/api/compliant/profile",
        data={"enabled": True, "settings": {"alcohol_product_types": ["wine"]}},
        headers=csrf_headers(page),
    )
    assert response.ok, response.text()


def test_wine_tab_page_and_exemption_plan(admin_page: Page):
    page = admin_page
    errors: list[str] = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    _switch_on_wine(page)

    page.goto("/compliant/nz-alcohol/wine")
    tabs = page.get_by_role("tablist", name="Compliance pages")
    expect(tabs.get_by_role("tab", name="Wine")).to_have_attribute("aria-selected", "true")
    expect(page.locator("[data-wine-root]")).to_have_attribute("aria-busy", "false")
    expect(page.get_by_role("heading", name="Wine", exact=True)).to_be_visible()
    expect(page.locator("[data-plan-chip]")).to_have_text("Not set")
    expect(page.locator("[data-wine-empty]")).to_be_visible()  # no winemaking steps yet

    page.get_by_role("button", name="Add plan details").click()  # the empty plan card offers it
    dialog = page.get_by_role("dialog", name="Your wine plan")
    dialog.get_by_text("Small winemaker exemption").click()
    dialog.get_by_label("Exemption started").fill("2026-03-01")
    dialog.get_by_role("button", name="Save plan").click()
    expect(dialog).to_be_hidden()
    expect(page.locator("[data-plan-chip]")).to_have_text("Exempt")
    expect(page.get_by_role("meter", name="Wine made in the exemption period")).to_be_visible()
    expect(page.locator("[data-plan-body]")).to_contain_text("of 20,000 L made since 1 Mar 2026")
    assert not [e for e in errors if "Alpine Expression Error" in e or "Content Security Policy" in e], errors


def test_wine_page_says_so_when_wine_is_off(admin_page: Page):
    admin_page.goto("/compliant/nz-alcohol/wine")
    expect(admin_page.locator("[data-wine-error]")).to_contain_text("Wine isn’t one of your product types")


def _add_shipments(org_id, days_back):
    from datetime import date, timedelta

    from app.core.db import SessionLocal
    from app.features.compliant.models import ComplianceRecord

    with SessionLocal() as db:
        for n in days_back:
            sample = n in (1, 106)
            details = {
                "kind": "trade_sample" if sample else "commercial",
                "litres": "0.375" if sample else "450",
                "market": "GB",
                "consignee": "The First Buyer" if n == 106 else f"Harbour Wines & Spirits {n}",
            }
            record = ComplianceRecord(
                org_id=org_id, framework_slug="wine-export", control_id="customs-export-clearance",
                record_type="lodgement", status="complete", title=f"Shipment {n}", details=details,
                evidence_reference=None if sample else f"TSW-{n}", period_start=date(2026, 12, 20) - timedelta(days=n),
            )  # fmt: skip
            db.add(record)
        db.commit()


@pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])
def test_the_consignments_on_record_can_all_be_read(admin_page: Page, size):
    """WINE-CONSIGNMENTS-NOT-SHOWN: a shipment could be recorded, and then not seen anywhere on the page."""
    page = admin_page
    page.set_viewport_size({"width": size[0], "height": size[1]})
    _switch_on_wine(page)
    plan = {"mode": "registered", "plan_reference": "WSMP 9", "wine_exporter": True}
    assert page.request.put("/api/compliant/wine/plan", data=plan, headers=csrf_headers(page)).ok
    page.goto("/compliant/nz-alcohol/wine")
    shipments = page.get_by_role("region", name="Consignments")
    expect(shipments).to_contain_text("No consignments recorded yet.")
    expect(shipments.get_by_role("button")).to_be_hidden()

    org_id = page.evaluate("fetch('/auth/me').then(r => r.json()).then(d => d.org_id || d.user.org_id)")
    _add_shipments(org_id, range(107))
    page.reload()
    rows = shipments.get_by_role("listitem")
    expect(rows).to_have_count(5)
    expect(rows.nth(0)).to_contain_text("450 L")
    expect(rows.nth(0)).to_contain_text("Shipped 20 Dec 2026 · Customs entry TSW-0")
    expect(rows.nth(1)).to_contain_text("Trade sample")
    expect(rows.nth(1)).to_contain_text("0.375 L")
    expect(shipments).to_contain_text("Showing 5 of 107 consignments.")
    # Somebody records more meanwhile, shipped between the oldest two: the oldest must still be reached.
    _add_shipments(org_id, [105] * 50)
    for shown in (55, 105):
        shipments.get_by_role("button", name="Show older consignments").click()
        expect(rows).to_have_count(shown)
    more = shipments.get_by_role("button")
    more.click()
    expect(rows).to_have_count(155)
    more.click()
    expect(rows).to_have_count(157)
    expect(shipments).to_contain_text("Showing 157 of 157 consignments.")
    expect(rows.last).to_contain_text("The First Buyer")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    shipments.get_by_role("button", name="Show the latest 5").click()
    expect(rows).to_have_count(5)


def test_an_older_servers_records_are_not_listed_as_shipments(admin_page: Page):
    """Codex on !1096: with an answer from before the list, a ticked check showed as 0 L to nobody."""
    page = admin_page
    _switch_on_wine(page)
    plan = {"mode": "registered", "plan_reference": "WSMP 9", "wine_exporter": True}
    assert page.request.put("/api/compliant/wine/plan", data=plan, headers=csrf_headers(page)).ok
    ticked = {"framework": "wine-export", "control": "customs-export-clearance", "title": "Checked Customs paperwork"}
    assert page.request.post("/api/compliant/wine/records", data=ticked, headers=csrf_headers(page)).ok

    def older(route):
        answer = route.fetch().json()
        record = {"id": "1", "title": "Checked Customs paperwork", "period_start": "2026-12-20", "details": {}}
        answer["export"]["consignments"] = [record]
        del answer["export"]["consignment_total"]
        route.fulfill(json=answer)

    page.route("**/api/compliant/wine", older)
    page.goto("/compliant/nz-alcohol/wine")
    expect(page.locator("[data-wine-root]")).to_have_attribute("aria-busy", "false")
    expect(page.locator("[data-levy]")).to_contain_text("0 L exported")
    expect(page.locator("[data-wine-error]")).to_be_hidden()
    expect(page.get_by_role("region", name="Consignments")).to_have_count(0)
    page.unroute("**/api/compliant/wine")
    page.reload()
    expect(page.get_by_role("region", name="Consignments")).to_contain_text("No consignments recorded yet.")


def test_checklist_record_and_problem_report_from_the_page(admin_page: Page):
    page = admin_page
    errors: list[str] = []
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    _switch_on_wine(page)
    page.goto("/compliant/nz-alcohol/wine")
    expect(page.locator("[data-wine-root]")).to_have_attribute("aria-busy", "false")
    checklist = page.locator("[data-checklist]")
    water = checklist.locator(".wine-row", has_text="Show water used is suitable")
    expect(water).to_contain_text("Not recorded")
    water.get_by_role("button", name="Record").click()
    dialog = page.get_by_role("dialog", name="Record a check")
    dialog.get_by_label("What was done").fill("Bore water test: within limits")
    dialog.get_by_role("button", name="Save").click()
    expect(dialog).to_be_hidden()
    expect(checklist.locator(".wine-row", has_text="Show water used is suitable")).to_contain_text("Done")

    page.get_by_role("button", name="Report a problem").first.click()
    problem = page.get_by_role("dialog", name="Report a problem")
    problem.get_by_text("Critical non-compliance").click()
    problem.get_by_label("What happened", exact=True).fill("Cleaning chemical found in a tank line")
    problem.get_by_role("button", name="Record and hold").click()
    expect(problem).to_be_hidden()
    expect(checklist.locator(".wine-row", has_text="Notify MPI within 24 hours")).to_contain_text("Due soon")
    assert not [e for e in errors if "Alpine Expression Error" in e or "Content Security Policy" in e], errors
