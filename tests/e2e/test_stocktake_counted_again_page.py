"""Two open counts found the same shortage. Once one is explained, the other says so and asks for a recount.

Set STOCKTAKE_SHOTS to a directory for screenshots.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.models.site import Site
from app.core.db.models.stock_location import StockLocation, StockTransfer
from app.core.db.models.stocktake import Stocktake, StocktakeLine, StocktakeResolution
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401 -- fixture re-export
from tests.e2e.test_staff_site_stock_page import BASE, _clean_stock, _member, user  # noqa: F401 -- fixture re-export
from tests.factories import InventoryItemFactory
from tests.test_crm import db, org  # noqa: F401 -- fixture re-export

pytestmark = pytest.mark.e2e


@pytest.fixture()
def gin(user, org, db):  # noqa: F811
    main = db.query(Site.id).filter(Site.org_id == org.id, Site.is_default.is_(True)).scalar()
    lot = {"org_id": org.id, "site_id": main, "inventory_type": "final_product", "unit": "bottles"}
    made = InventoryItemFactory(name="Orris gin", supplier_batch_number="OG-7", quantity="50", **lot)
    InventoryItemFactory(name="Sloe gin", supplier_batch_number="SG-2", quantity="20", **lot)
    db.commit()
    yield made.id
    db.rollback()
    for model in (StocktakeResolution, StocktakeLine, Stocktake, InventoryMovement, InventoryWastage, StockTransfer):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()
    db.query(InventoryItem).filter(InventoryItem.org_id == org.id).delete(synchronize_session=False)
    db.query(StockLocation).filter(StockLocation.org_id == org.id).delete(synchronize_session=False)
    db.commit()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize(("width", "height"), [(1440, 900), (1280, 800), (390, 844)])
def test_the_second_count_asks_for_a_recount(gin, sales_page, db, width, height, theme):  # noqa: F811
    page = sales_page
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/stocktake")
    page.evaluate("theme => localStorage.setItem('spa-theme', theme)", theme)
    page.reload()
    counts = []
    for start in ("Start stocktake", "Inspector is here"):
        page.goto(f"{BASE}/core/stocktake")
        page.get_by_role("button", name=start).click()
        page.get_by_role("spinbutton", name="Counted Orris gin OG-7").fill("47")
        page.locator(".st-line", has_text="Orris gin").get_by_role("button", name="Save").click()
        expect(page.get_by_label("Reason", exact=True)).to_be_visible()
        counts.append(page.url)

    def write_off():
        page.get_by_label("Reason", exact=True).select_option("unexplained_loss")
        page.get_by_role("button", name="Resolve").click()

    page.goto(counts[0])
    write_off()
    expect(page.locator("[data-st-message]")).to_have_text("Recorded.")
    page.goto(counts[1])
    write_off()
    line = page.locator(".st-line", has_text="Orris gin")
    page.wait_for_load_state("networkidle")
    if shots := os.environ.get("STOCKTAKE_SHOTS"):
        line.evaluate("el => el.scrollIntoView({ block: 'center' })")
        page.wait_for_timeout(300)
        page.screenshot(path=str(Path(shots) / f"{os.environ.get('SHOT', 'after')}-{width}-{theme}.png"))
    expect(line.get_by_role("alert")).to_have_text(
        "The stock of Orris gin was corrected after you counted it, so this difference may already be explained. "
        "It holds 47 bottles now. Count it again first"
    )
    expect(line.get_by_role("alert")).to_be_in_viewport()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    line.get_by_role("button", name="Recount").click()
    expect(line).to_contain_text("Matches")
    db.expire_all()
    assert db.get(InventoryItem, gin).quantity == 47


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize(("width", "height"), [(1440, 900), (1280, 800), (390, 844)])
def test_a_finished_count_can_still_settle_its_difference(gin, sales_page, db, width, height, theme):  # noqa: F811
    """The first count finished with 3 under investigation. The second then wrote those 3 off."""
    page = sales_page
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/stocktake")
    page.evaluate("theme => localStorage.setItem('spa-theme', theme)", theme)
    page.reload()
    line = page.locator(".st-line", has_text="Orris gin")

    def start(name):
        page.goto(f"{BASE}/core/stocktake")
        page.get_by_role("button", name=name).click()
        page.get_by_role("spinbutton", name="Counted Orris gin OG-7").fill("47")
        line.get_by_role("button", name="Save").click()
        expect(page.get_by_label("Reason", exact=True)).to_be_visible()

    def resolve(reason):
        page.get_by_label("Reason", exact=True).select_option(reason)
        page.get_by_role("button", name="Resolve").click()

    start("Start stocktake")
    finished = page.url
    resolve("investigating")
    expect(line).to_contain_text("Investigating until")
    page.get_by_role("spinbutton", name="Counted Sloe gin SG-2").fill("20")
    page.locator(".st-line", has_text="Sloe gin").get_by_role("button", name="Save").click()
    page.get_by_role("button", name="Finish stocktake").click()
    expect(page.locator("[data-st-message]")).to_have_text("Stocktake finished.")
    line.get_by_role("button", name="Recount").click()
    expect(line).to_contain_text("Difference to resolve")

    start("Inspector is here")
    resolve("unexplained_loss")
    expect(page.locator("[data-st-message]")).to_have_text("Recorded.")

    page.goto(finished)
    resolve("unexplained_loss")
    expect(line.get_by_role("alert")).to_contain_text("It holds 47 bottles now. Count it again first")
    page.wait_for_load_state("networkidle")
    if shots := os.environ.get("STOCKTAKE_SHOTS"):
        line.evaluate("el => el.scrollIntoView({ block: 'center' })")
        page.wait_for_timeout(300)
        page.screenshot(path=str(Path(shots) / f"finished-{os.environ.get('SHOT', 'after')}-{width}-{theme}.png"))
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    line.get_by_role("button", name="Recount").click()
    expect(line).to_contain_text("Matches")
    expect(line.get_by_role("spinbutton")).to_have_count(0)
    db.expire_all()
    assert db.get(InventoryItem, gin).quantity == 47
