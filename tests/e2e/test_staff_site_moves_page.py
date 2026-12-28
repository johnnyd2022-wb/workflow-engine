"""Moving stock between places at one site for someone limited to it, in a browser (S2S-SITES-STAFF): the places on
their side of the licensed area's boundary are offered, in the Move form and in a stocktake, and no others.

The release gate is off in the code; it is switched on here. Set STAFF_SITE_SHOTS to a directory for screenshots.
"""

from __future__ import annotations

from uuid import UUID

import pytest
from playwright.sync_api import expect

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.site import Site
from app.core.db.models.stock_location import StockLocation, StockTransfer
from app.core.db.models.stocktake import Stocktake, StocktakeLine, StocktakeResolution
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401 -- fixture re-export
from tests.e2e.test_staff_site_stock_page import (  # noqa: F401 -- fixture re-export
    BASE,
    ROWS,
    SIZES,
    _clean_stock,
    _member,
    _shot,
    limited,
    user,
)
from tests.e2e.test_staff_site_stocktakes_page import _fits, _watch
from tests.factories import InventoryItemFactory
from tests.test_crm import db, org  # noqa: F401 -- fixture re-export

pytestmark = pytest.mark.e2e


@pytest.fixture()
def shelves(limited, org, db):  # noqa: F811
    """Gin in the bond store's main area. The rack is inside the licensed area with it, the porch outside; the main
    site has a place of its own."""
    main = db.query(Site.id).filter(Site.org_id == org.id, Site.is_default.is_(True)).scalar()
    bond = UUID(limited["id"])
    for name, site_id, inside in (("Rack", bond, True), ("Porch", bond, False), ("Main site shelf", main, True)):
        db.add(StockLocation(org_id=org.id, name=name, site_id=site_id, inside_licensed_area=inside))
    lot = {"inventory_type": "final_product", "quantity": "20", "unit": "bottles", "supplier_batch_number": "OG-7"}
    gin = InventoryItemFactory(org_id=org.id, site_id=bond, name="Orris gin", **lot).id
    db.commit()
    yield gin
    db.rollback()
    for model in (StocktakeResolution, StocktakeLine, Stocktake, InventoryMovement, StockTransfer):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def _on_the_rack(db, org):  # noqa: F811
    db.expire_all()
    db.rollback()
    return (
        db.query(InventoryItem.quantity)
        .join(StockLocation, StockLocation.id == InventoryItem.location_id)
        .filter(StockLocation.org_id == org.id, StockLocation.name == "Rack")
        .scalar()
    )


@pytest.mark.parametrize("size", SIZES)
def test_they_move_stock_to_another_place_at_their_site(limited, shelves, sales_page, org, db, size):  # noqa: F811
    main = db.query(Site.name).filter(Site.org_id == org.id, Site.is_default.is_(True)).scalar()
    page = sales_page
    refused, errors = _watch(page)
    width, height = SIZES[size]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/inventory/view")
    page.locator(ROWS).filter(has_text="Orris gin").click()
    page.locator(".inv-drawer").get_by_role("button", name="Move…").click()
    dialog = page.locator("[data-move-dialog]")
    expect(dialog.locator("#mv-to option")).to_have_text(["Choose where…", "Rack", main])
    dialog.locator("#mv-to").select_option(label="Rack")
    dialog.locator("#mv-quantity").fill("5")
    expect(dialog.locator("#mv-carrier")).to_be_hidden()  # one step: nothing travels
    assert _fits(page)
    page.wait_for_timeout(300)
    _shot(page, f"within-{size}")
    dialog.get_by_role("button", name="Move", exact=True).click()
    expect(page.locator("[data-inv-moved]")).to_contain_text("Rack")
    page.wait_for_load_state("networkidle")
    assert _on_the_rack(db, org) == 5
    assert refused == [] and errors == []


@pytest.mark.parametrize("size", SIZES)
def test_stock_found_elsewhere_at_their_site(limited, shelves, sales_page, org, db, size):  # noqa: F811
    page = sales_page
    refused, errors = _watch(page)
    width, height = SIZES[size]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/stocktake")
    page.get_by_role("button", name="Start stocktake").click()
    page.get_by_role("spinbutton", name="Counted Orris gin OG-7").fill("17")
    page.get_by_role("button", name="Save").click()
    reason, place = page.get_by_label("Reason", exact=True), page.get_by_label("Place", exact=True)
    expect(reason).to_have_value("found_elsewhere")
    expect(reason.locator("option:checked")).to_have_text("Found elsewhere at this site")
    expect(place.locator("option")).to_have_text(["Where?", "Rack"])
    place.select_option(label="Rack")
    assert _fits(page)
    reason.scroll_into_view_if_needed()
    _shot(page, f"found-{size}")
    page.get_by_role("button", name="Resolve").click()
    page.get_by_role("button", name="Finish stocktake").click()
    expect(page.locator("[data-st-message]")).to_have_text("Stocktake finished.")
    page.wait_for_load_state("networkidle")
    assert _on_the_rack(db, org) == 3
    assert refused == [] and errors == []
