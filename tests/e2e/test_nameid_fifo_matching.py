"""Batch matching: a sale whose mapping names no product waits for the owner to pick one (NAMEID-FIFO).

Two workflows each make a "Gin 700ml". A mapping made before mappings named a workflow output
can't say whose stock a sale takes, so the sale takes none and the page asks which product it
is, labelled "Workflow – Output". Picking one and re-running matching takes that product's
stock and only it. No id is shown.
"""

import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.user import UserRole
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.db.repositories.organisation_repo import OrganisationRepository
from app.core.db.repositories.user_repo import UserRepository
from app.core.security.auth_service import AuthService
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401
from tests.product_outputs import declare_output
from tests.test_nameid_fifo import _cleanup
from tests.uuid_text import visible_uuids

pytestmark = pytest.mark.e2e


@pytest.fixture()
def org(db):
    organisation = OrganisationRepository(db).create_org(f"NameID FIFO UI {uuid4().hex[:8]}")
    db.commit()
    yield organisation
    from app.core.db.models.user import User

    db.rollback()
    from app.core.db.models.audit_log import AuditLog

    db.query(AuditLog).filter(AuditLog.org_id == organisation.id).delete(synchronize_session=False)
    db.query(User).filter(User.org_id == organisation.id).delete(synchronize_session=False)
    db.commit()
    _cleanup(db, organisation.id)


@pytest.fixture()
def user(db, org):
    user = UserRepository(db).create_user(
        org_id=org.id,
        email=f"nameid-fifo-{uuid4().hex}@test.com",
        password_hash=AuthService.hash_password("TestPass123!"),
        role=UserRole.ADMIN,
    )
    db.commit()
    return user


def test_owner_picks_the_product_for_an_ambiguous_mapping_and_only_its_stock_is_taken(sales_page, db, org):  # noqa: F811
    navy = declare_output(db, org.id, "Gin 700ml", workflow="Navy Strength")
    seasonal = declare_output(db, org.id, "Gin 700ml", workflow="Seasonal Batch")
    repo = InventoryRepository(db)
    lots = {
        output: repo.create_inventory_item(
            org_id=org.id,
            name="Gin 700ml",
            quantity="10",
            unit="bottles",
            inventory_type="final_product",
            supplier_batch_number=f"B-{index}",
            source_output_id=output,
            extra_data={"batch_number": index},
        )
        for index, output in enumerate((navy, seasonal), start=1)
    }
    db.add(
        ProductMapping(
            org_id=org.id, biz_e_product_name="Gin 700ml", xero_description_pattern="House gin", match_type="exact"
        )
    )
    invoice = XeroInvoice(
        org_id=org.id,
        xero_invoice_id=f"inv-{uuid4()}",
        xero_tenant_id="t",
        invoice_type="ACCREC",
        status="AUTHORISED",
        invoice_number="INV-2041",
        date=date.today(),
    )
    db.add(invoice)
    db.flush()
    db.add(
        XeroInvoiceLineItem(
            org_id=org.id, invoice_id=invoice.id, xero_line_item_id="l1", description="House gin", quantity=Decimal(3)
        )
    )
    db.commit()

    page = sales_page
    page.goto("https://crm.test/crm/matching")
    row = page.locator(".mt-row", has_text="House gin")
    expect(row).to_contain_text("doesn't say which workflow output it sells")
    picker = row.get_by_role("combobox", name="Product for House gin")
    expect(picker.locator("option")).to_have_text(
        ["Choose the product…", "Navy Strength – Gin 700ml", "Seasonal Batch – Gin 700ml"]
    )
    assert visible_uuids(page.content()) == []
    _shots(page)

    picker.select_option(label="Seasonal Batch – Gin 700ml")
    row.get_by_role("button", name="Save product").click()
    expect(page.get_by_text("Mapped to Seasonal Batch – Gin 700ml")).to_be_visible()
    page.get_by_role("button", name="Re-run matching").first.click()
    expect(page.get_by_text("Matching re-run: 1 matched")).to_be_visible()

    db.expire_all()
    assert Decimal(str(db.get(InventoryItem, lots[seasonal].id).quantity)) == Decimal(7)
    assert Decimal(str(db.get(InventoryItem, lots[navy].id).quantity)) == Decimal(10)


def _shots(page, prefix="matching", button="Save product"):
    """Screenshots for review when NAMEID_SHOTS_DIR is set: three layouts, light and dark."""
    target = os.environ.get("NAMEID_SHOTS_DIR")
    if not target:
        return
    out = Path(target)
    out.mkdir(parents=True, exist_ok=True)
    for layout, width, height in (("desktop", 1440, 900), ("laptop", 1280, 800), ("phone", 390, 844)):
        for theme in ("light", "dark"):
            page.set_viewport_size({"width": width, "height": height})
            page.evaluate("mode => document.documentElement.setAttribute('data-spa-theme', mode)", theme)
            page.wait_for_timeout(250)
            if width <= 480:
                overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
                assert overflow <= 0, f"the page scrolls sideways by {overflow}px on a phone"
            page.screenshot(path=str(out / f"{prefix}-{layout}-{theme}.png"), full_page=True)
            if width <= 480:  # fixed chrome is judged in the viewport: the button must clear the bottom nav
                page.get_by_role("button", name=button).first.evaluate("b => b.scrollIntoView({block: 'center'})")
                page.wait_for_timeout(250)
                page.screenshot(path=str(out / f"{prefix}-{layout}-{theme}-viewport.png"))
    page.evaluate("document.documentElement.setAttribute('data-spa-theme', 'light')")
    page.set_viewport_size({"width": 1440, "height": 900})


def test_go_live_counts_each_same_named_product_by_its_own_output_and_asks_about_the_rest(sales_page, client, db, org):  # noqa: F811
    """Opening stock: one row per workflow output; a line with no product waits for a pick."""
    navy = declare_output(db, org.id, "Gin 700ml", workflow="Navy Strength")
    seasonal = declare_output(db, org.id, "Gin 700ml", workflow="Seasonal Batch")
    assert client.put("/api/core/go-live", json={"go_live_date": "2026-10-01"}).status_code == 200
    # A line recorded before opening stock carried its product: nothing says whose it is.
    waiting = InventoryRepository(db).create_inventory_item(
        org_id=org.id,
        name="Gin 700ml",
        quantity="4",
        unit="bottles",
        inventory_type="final_product",
        supplier_batch_number="OLD-1",
        extra_data={"opening_stock": True, "opening_as_of": "2026-10-01"},
    )
    db.commit()

    page = sales_page
    page.goto("https://crm.test/core/go-live")
    boxes = page.locator("[data-gl-products] .gl-product")
    expect(boxes).to_have_count(2)
    seasonal_box = boxes.filter(has_text="Seasonal Batch")
    seasonal_box.locator('[data-k="quantity"]').fill("12")
    seasonal_box.locator('[data-k="batch_id"]').fill("S-1")
    page.locator("[data-gl-save-count]").click()
    expect(page.get_by_text("Recorded 1 line of opening stock.")).to_be_visible()

    row = page.locator("[data-gl-opening-rows] tr", has_text="OLD-1")
    picker = row.get_by_role("combobox", name="Product for Gin 700ml")
    expect(picker.locator("option")).to_have_text(
        ["Choose the product…", "Navy Strength – Gin 700ml", "Seasonal Batch – Gin 700ml"]
    )
    assert visible_uuids(page.content()) == []
    _shots(page, "go-live", button="Save product")
    picker.select_option(label="Navy Strength – Gin 700ml")
    row.get_by_role("button", name="Save product").click()
    expect(page.locator("[data-gl-opening-rows] tr", has_text="OLD-1")).to_contain_text("Navy Strength – Gin 700ml")

    db.expire_all()
    assert db.get(InventoryItem, waiting.id).source_output_id == navy
    counted = (
        db.query(InventoryItem)
        .filter(InventoryItem.org_id == org.id, InventoryItem.supplier_batch_number == "S-1")
        .one()
    )
    assert counted.source_output_id == seasonal


@pytest.mark.parametrize("quantity", ["120", "2.2"])
def test_matching_quantity_fits_its_input_on_a_phone(sales_page, quantity):  # noqa: F811
    page = sales_page
    page.set_viewport_size({"width": 390, "height": 844})
    sale = {
        "invoice_id": "fractional-sale",
        "line_key": "one",
        "product_name": "Harbour Dry Gin",
        "source_output_id": "gin",
        "reason": "awaiting_assignment",
        "quantity": quantity,
    }
    page.route("**/api/crm/matching", lambda route: route.fulfill(json={"mode": "manual", "to_assign": [sale]}))
    page.route(
        "**/api/crm/matching/candidates?*",
        lambda route: route.fulfill(
            json={"batches": [{"inventory_item_id": "a", "batch": "VAT40", "available": quantity, "unit": "L"}]}
        ),
    )
    page.goto("https://crm.test/crm/matching")
    page.get_by_role("button", name="Choose batch").click()
    field = page.get_by_role("spinbutton", name="Quantity from VAT40")
    expect(field).to_have_value(quantity)
    assert field.evaluate("""input => {
        const style = getComputedStyle(input);
        const text = document.createElement('canvas').getContext('2d');
        text.font = `${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
        const available = input.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
        // Leave room for Chromium's native spin button as well as the quantity.
        return available >= text.measureText(input.value).width + 16;
    }""")
