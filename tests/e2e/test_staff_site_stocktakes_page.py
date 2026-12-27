"""A stocktake by someone limited to some sites, in a browser (S2S-SITES-STAFF): they count their site, explain what
is missing and finish, and are shown nothing they would be refused.

The release gate is off in the code; it is switched on here. Set STAFF_SITE_SHOTS to a directory for screenshots.
"""

from __future__ import annotations

from uuid import UUID

import pytest
from playwright.sync_api import expect

from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.models.org_role import OrgRole
from app.core.db.models.org_role_site import OrgRoleSite
from app.core.db.models.site import Site
from app.core.db.models.stocktake import Stocktake, StocktakeLine, StocktakeResolution
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401 -- fixture re-export
from tests.e2e.test_staff_site_stock_page import (  # noqa: F401 -- fixture re-export
    BASE,
    SIZES,
    _clean_stock,
    _member,
    _shot,
    limited,
    user,
)
from tests.factories import InventoryItemFactory
from tests.test_crm import db, org  # noqa: F401 -- fixture re-export

pytestmark = pytest.mark.e2e


@pytest.fixture()
def bottles(limited, org, db):  # noqa: F811
    """Finished bottles at the bond store, where this person works, and at the main site."""
    main = db.query(Site.id).filter(Site.org_id == org.id, Site.is_default.is_(True)).scalar()
    lot = {"org_id": org.id, "inventory_type": "final_product", "quantity": "20", "unit": "bottles"}
    InventoryItemFactory(site_id=UUID(limited["id"]), name="Orris gin", supplier_batch_number="OG-7", **lot)
    InventoryItemFactory(site_id=main, name="Main site gin", **lot)
    yield main
    db.rollback()
    for model in (StocktakeResolution, StocktakeLine, Stocktake, InventoryMovement, InventoryWastage):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def _watch(page):
    refused, errors = [], []
    page.on("response", lambda r: refused.append((r.status, r.url)) if r.status >= 400 else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    return refused, errors


def _fits(page):
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("size", SIZES)
def test_they_count_their_site_and_explain_what_is_missing(limited, bottles, sales_page, size):  # noqa: F811
    page = sales_page
    refused, errors = _watch(page)
    width, height = SIZES[size]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/inventory/view")
    page.wait_for_load_state("networkidle")
    _shot(page, f"inventory-{size}")
    page.get_by_role("link", name="Stocktake").click()
    page.wait_for_url("**/core/stocktake")
    expect(page.locator("[data-st-position]")).to_contain_text("Orris gin")
    page.wait_for_load_state("networkidle")
    expect(page.locator("body")).not_to_contain_text("Main site")
    expect(page.locator("[data-st-schedule-form]")).to_be_hidden()
    assert _fits(page)
    _shot(page, f"home-{size}")
    page.get_by_role("button", name="Start stocktake").click()
    page.get_by_role("spinbutton", name="Counted Orris gin OG-7").fill("17")
    page.get_by_role("button", name="Save").click()
    reasons = page.get_by_label("Reason", exact=True)
    expect(reasons).to_be_visible()
    offered = reasons.locator("option").evaluate_all("els => els.map(e => e.value)")
    assert offered == ["removed_unrecorded", "broken", "investigating", "unexplained_loss"]
    expect(page.locator("[data-st-recon-view]")).to_be_hidden()
    assert _fits(page)
    _shot(page, f"count-{size}")
    reasons.select_option("broken")
    page.get_by_role("button", name="Resolve").click()
    page.get_by_role("button", name="Finish stocktake").click()
    expect(page.locator("[data-st-message]")).to_have_text("Stocktake finished.")
    _shot(page, f"finished-{size}")
    page.get_by_role("button", name="Back to stocktakes").click()
    expect(page.locator("[data-st-history] li")).to_have_count(1)
    page.wait_for_load_state("networkidle")
    assert refused == [] and errors == []


def test_with_two_sites_they_choose_which_to_count(limited, bottles, org, db, sales_page):  # noqa: F811
    role = db.query(OrgRole).filter(OrgRole.org_id == org.id, OrgRole.site_access_mode == "selected").one()
    db.add(OrgRoleSite(org_id=org.id, role_id=role.id, site_id=bottles))
    db.commit()
    page = sales_page
    refused, errors = _watch(page)
    page.goto(f"{BASE}/core/stocktake")
    page.wait_for_load_state("networkidle")
    pick = page.get_by_label("Count at")
    _shot(page, "two-desktop")
    pick.select_option(limited["id"])
    page.get_by_role("button", name="Start stocktake").click()
    expect(page.locator("[data-st-lines]")).to_contain_text("Orris gin")
    expect(page.locator("[data-st-lines]")).not_to_contain_text("Main site gin")
    assert refused == [] and errors == []
