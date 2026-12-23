"""With several sites on, each site is counted, resolved and finished on its own, two at once if need be."""

from uuid import uuid4

import pytest
from playwright.sync_api import expect

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.site import Site
from app.features.compliant.modules.nz_alcohol import premises
from tests.e2e.conftest import csrf_headers
from tests.e2e.source_to_sale.conftest import BATCH, PRODUCT
from tests.factories import grant_multi_site
from tests.test_customs_premises import coverage_data, licence_data

pytestmark = pytest.mark.e2e

SIZES = pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["mobile", "laptop", "desktop"])


@pytest.fixture
def two_sites(alcohol_scenario):
    """The scenario's distillery (50 bottles) and a licensed bond store (20 bottles of another batch)."""
    page, db, org_id, repo = (alcohol_scenario[key] for key in ("page", "db", "org_id", "repo"))
    grant_multi_site(db, org_id)
    enabled = page.request.put("/api/core/sites/settings", data={"enabled": True}, headers=csrf_headers(page))
    assert enabled.status == 200, enabled.text()
    db.expire_all()
    main = db.query(Site).filter(Site.org_id == org_id, Site.is_default.is_(True)).one()
    bond = Site(id=uuid4(), org_id=org_id, name="Bond store", kind="storage", is_active=True)
    db.add(bond)
    db.flush()
    for site, number, kind in ((main, "CCA-1", "lma"), (bond, "CCA-2", "oss")):
        licence = premises.add_licence(db, org_id, licence_data(number=number, kind=kind))
        premises.add_coverage(db, org_id, coverage_data(licence, site))
    gin = db.query(InventoryItem).filter_by(id=alcohol_scenario["final"].id).one()
    repo.create_inventory_item(
        org_id,
        PRODUCT,
        "20",
        "bottles",
        "final_product",
        supplier_batch_number="BOND-1",
        source_output_id=gin.source_output_id,
        extra_data={"abv_percent": "44"},
        site_id=bond.id,
    )
    db.commit()
    return {**alcohol_scenario, "bond": bond}


@SIZES
def test_two_sites_are_counted_side_by_side(two_sites, size):
    page = two_sites["page"]
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto("/core/stocktake")
    site = page.get_by_label("Count at")
    start = page.get_by_role("button", name="Start stocktake")
    carry_on = page.get_by_role("button", name="Continue stocktake")
    title = page.locator("[data-st-count-title]")
    lines = page.locator(".st-line")
    fits = "document.documentElement.scrollWidth <= window.innerWidth"

    start.click()  # opens on the default site
    expect(title).to_contain_text("Stocktake at Main site")
    expect(lines).to_have_count(1)
    expect(lines).to_contain_text(BATCH)
    page.get_by_role("button", name="Back to stocktakes").click()
    expect(carry_on).to_be_visible()
    expect(start).to_be_hidden()
    assert page.evaluate(fits)

    # The main site's open count doesn't stop the bond store's.
    site.select_option(label="Bond store")
    expect(carry_on).to_be_hidden()
    start.click()
    expect(title).to_contain_text("Stocktake at Bond store")
    expect(lines).to_have_count(1)
    expect(lines).to_contain_text("BOND-1")
    lines.locator("input[type='number']").fill("18")
    lines.get_by_role("button", name="Save").click()
    lines.get_by_label("Reason", exact=True).select_option(label="Can't explain (confirmed loss)")
    lines.get_by_role("button", name="Resolve").click()
    expect(lines).to_contain_text("Resolved")
    page.get_by_role("button", name="Finish stocktake").click()
    expect(page.locator("[data-st-message]")).to_have_text("Stocktake finished.")
    row = page.locator("[data-st-recon-rows] tr")
    expect(row.locator("[data-label='Sent to other sites']")).to_have_text("0")
    expect(row.locator("[data-label='Counted']")).to_have_text("18")
    assert page.evaluate(fits)

    page.get_by_role("button", name="Back to stocktakes").click()
    history = page.locator("[data-st-history] li")
    expect(history.filter(has_text="Bond store")).to_contain_text("Finished")
    expect(history.filter(has_text="Main site")).to_contain_text("In progress")
    schedule = page.locator("[data-st-schedule-sites] li")
    expect(schedule.filter(has_text="Bond store")).to_contain_text("Last finished")
    expect(schedule.filter(has_text="Main site")).to_contain_text("Not counted yet")
    expect(page.locator("[data-st-position]")).to_contain_text("Bond store · Main area")

    # The Customs page follows the site last worked at, and shows that site's count.
    page.goto("/compliant/nz-alcohol/customs/stock")
    outcome = page.locator("[data-stocktake-outcome]")
    expect(outcome).to_contain_text("count at Bond store found")
    page.locator("[data-stock-site] select").select_option(label="Main site (default)")
    expect(outcome).to_contain_text("is still being counted")
    assert page.evaluate(fits)


def test_a_single_site_business_sees_no_site_choice(alcohol_scenario):
    page = alcohol_scenario["page"]
    page.goto("/core/stocktake")
    page.get_by_role("button", name="Start stocktake").click()
    expect(page.locator("[data-st-count-title]")).not_to_contain_text(" at ")
    expect(page.locator("[data-st-recon-rows] tr")).to_have_count(1)
    expect(page.get_by_role("columnheader", name="Sent to other sites")).to_have_count(0)
    page.get_by_role("button", name="Back to stocktakes").click()
    expect(page.locator("[data-st-schedule-text]")).to_contain_text("No stocktake finished yet")
    expect(page.locator("[data-site-select]")).to_have_count(0)
    expect(page.locator("[data-st-schedule-sites]")).to_be_hidden()
