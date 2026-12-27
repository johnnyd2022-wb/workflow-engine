"""What a stocktake suggests first for a difference, to someone who works at every site. Some reasons write stock off
and may owe duty, so which one is already chosen matters: Resolve takes it as it stands."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.site import Site
from app.core.db.models.stock_location import StockLocation, StockTransfer
from app.core.db.models.stocktake import Stocktake, StocktakeLine, StocktakeResolution
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401 -- fixture re-export
from tests.e2e.test_staff_site_stock_page import BASE, _clean_stock, _member, user  # noqa: F401 -- fixture re-export
from tests.factories import InventoryItemFactory
from tests.test_crm import db, org  # noqa: F401 -- fixture re-export

pytestmark = pytest.mark.e2e


@pytest.fixture()
def racked(user, org, db):  # noqa: F811
    """Gin on the only named place there is."""
    main = db.query(Site.id).filter(Site.org_id == org.id, Site.is_default.is_(True)).scalar()
    rack = StockLocation(org_id=org.id, name="Rack", site_id=main, inside_licensed_area=True)
    db.add(rack)
    db.flush()
    lot = {"inventory_type": "final_product", "quantity": "20", "unit": "bottles", "supplier_batch_number": "OG-7"}
    InventoryItemFactory(org_id=org.id, site_id=main, location_id=rack.id, name="Orris gin", **lot)
    db.commit()
    yield
    db.rollback()
    for model in (StocktakeResolution, StocktakeLine, Stocktake, InventoryMovement, StockTransfer):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


@pytest.mark.parametrize(("counted", "first"), [("17", "found_elsewhere"), ("23", "returned")])
def test_with_one_named_place_it_asks_where_before_writing_off(racked, sales_page, counted, first):  # noqa: F811
    page = sales_page
    page.goto(f"{BASE}/core/stocktake")
    page.get_by_role("button", name="Start stocktake").click()
    page.get_by_role("spinbutton", name="Counted Orris gin OG-7").fill(counted)
    page.get_by_role("button", name="Save").click()
    reason = page.get_by_label("Reason", exact=True)
    expect(reason).to_have_value(first)
    expect(page.get_by_label("Place", exact=True)).to_be_visible()
    words = {
        "found_elsewhere": "Found elsewhere (rep, event, other store)",
        "returned": "Came back from a rep or event",
    }
    expect(reason.locator("option:checked")).to_have_text(words[first])
