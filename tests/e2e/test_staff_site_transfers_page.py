"""Moving stock between sites for someone limited to one of them, in a browser (S2S-SITES-STAFF): they send from their
site, receive what is coming to it, and are asked nothing and shown nothing about the other end that they can't use.

The release gate is off in the code; it is switched on here. Set STAFF_SITE_SHOTS to a directory for screenshots.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from playwright.sync_api import expect
from sqlalchemy import text

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.org_role_site import OrgRoleSite
from app.core.db.models.site import Site
from app.core.db.models.site_transfer import SiteStockReceipt, SiteStockTransfer
from app.core.db.models.user import User
from app.features.site_transfers import service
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
from tests.test_crm import db, org  # noqa: F401 -- fixture re-export
from tests.test_site_transfers import permit

pytestmark = pytest.mark.e2e


@pytest.fixture()
def coming(limited, user, org, db):  # noqa: F811
    """Juniper on its way from the main site to the bond store, where this person works."""
    lot = db.query(InventoryItem).filter(InventoryItem.org_id == org.id, InventoryItem.site_id != limited["id"]).one()
    body = {"source_item_id": str(lot.id), "destination_site_id": limited["id"], "quantity": "3"}
    body |= {"carrier": "Own van", "consignment_reference": "MV-IN"}
    transfer, _ = service.dispatch(db, org.id, db.get(User, user.id).id, str(uuid4()), body, permit)
    db.commit()
    yield str(transfer.id)
    db.rollback()
    db.execute(text("SELECT set_config('app.migration_mode','1',true)"))  # receipts are otherwise immutable
    db.execute(text("UPDATE inventory_items SET transfer_receipt_id=NULL WHERE org_id=:o"), {"o": org.id})
    for model in (InventoryMovement, SiteStockReceipt, SiteStockTransfer):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


@pytest.mark.parametrize("size", SIZES)
def test_they_send_from_their_site_and_receive_at_it(limited, coming, sales_page, org, db, size):  # noqa: F811
    main = db.query(Site.name).filter(Site.org_id == org.id, Site.is_default.is_(True)).scalar()
    page, refused, errors = sales_page, [], []
    page.on("response", lambda r: refused.append((r.status, r.url)) if r.status >= 400 else None)
    page.on("pageerror", lambda e: errors.append(str(e)))
    width, height = SIZES[size]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/inventory/view")
    page.locator(ROWS).first.click()
    page.locator(".inv-drawer").get_by_role("button", name="Move…").click()
    dialog = page.locator("[data-move-dialog]")
    # Another site by name, without the places inside it. Their own has no other place to put it.
    expect(dialog.locator("#mv-to option")).to_have_text(["Choose where…", main])
    dialog.locator("#mv-to").select_option(label=main)
    dialog.locator("#mv-quantity").fill("2")
    dialog.locator("#mv-carrier").fill("Own van")
    page.wait_for_timeout(300)
    _shot(page, f"move-{size}")
    dialog.get_by_role("button", name="Dispatch").click()
    expect(page.locator("[data-inv-moved]")).to_contain_text(f"On its way to {main}")

    page.goto(f"{BASE}/core/site-transfers")
    arriving = page.locator("[data-transfers-arriving-list] article")
    expect(arriving).to_have_count(1)
    expect(arriving).to_contain_text("Juniper")
    sent = page.locator("[data-transfers-list] article")
    expect(sent).to_have_count(1)
    expect(sent).to_contain_text("Orris")
    expect(sent.get_by_role("button")).to_have_count(0)
    page.wait_for_load_state("networkidle")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, f"transfers-{size}")

    # More than was sent comes off the other site's books, so it isn't theirs to record.
    arriving.get_by_role("button", name="Something’s different").click()
    arriving.get_by_label("Arrived in good order").fill("9")
    expect(page.locator("[data-transfers-message]")).to_contain_text(f"needs someone who works at {main} too")
    expect(arriving.get_by_role("button", name="Record receipt")).to_be_disabled()
    _shot(page, f"extra-{size}")
    arriving.get_by_role("button", name="Received in full").click()
    expect(page.locator("[data-transfers-done]")).to_contain_text("receipt recorded at Bond store")
    expect(page.locator("[data-transfers-arriving]")).to_be_hidden()
    assert refused == [] and errors == []


@pytest.mark.parametrize("size", SIZES)
def test_the_docket_from_their_end(limited, coming, sales_page, size):  # noqa: F811
    page = sales_page
    width, height = SIZES[size]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{BASE}/core/site-transfers/{coming}/docket")
    expect(page.locator("body")).to_contain_text("Bond store")
    expect(page.locator("body")).to_contain_text("printed by someone who works at every site")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, f"docket-{size}")


def test_a_docket_scanned_for_someone_elses_delivery(limited, coming, sales_page, org, db):  # noqa: F811
    """The code opens the page either way; it says no more than an unknown one would."""
    other = Site(org_id=org.id, name="Second store")
    db.add(other)
    db.flush()
    db.query(OrgRoleSite).filter(OrgRoleSite.org_id == org.id).update({"site_id": other.id}, synchronize_session=False)
    db.commit()
    for transfer in (coming, str(UUID(int=1))):
        sales_page.goto(f"{BASE}/core/site-transfers?transfer={transfer}")
        expect(sales_page.locator("[data-transfers-message]")).to_contain_text("doesn’t match a delivery of yours")
        expect(sales_page.locator("article")).to_have_count(0)
