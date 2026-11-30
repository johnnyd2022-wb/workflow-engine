"""IMG-COMPLIANT in the browser: Core's product photos on the Customs and NP3 pages.

Spec .agents/specs/img_compliant.md, AC6 (placeholder vs photo), AC9 (excise entry) and AC10 (stock
rows). Photos are uploaded through Core's own API; the batch lot is made by completing a real
Production step, so the stock row resolves its photo through the lot's recorded lineage.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from PIL import Image
from playwright.sync_api import expect

from tests.e2e.conftest import assert_clean_page, attach_probe, csrf_headers, login_through_ui

pytestmark = pytest.mark.e2e


def _months_back(n: int) -> date:
    today = date.today()
    serial = today.year * 12 + today.month - 1 - n
    return date(serial // 12, serial % 12 + 1, 1)


def _photo() -> bytes:
    out = BytesIO()
    Image.new("RGB", (120, 180), "darkgreen").save(out, "JPEG")
    return out.getvalue()


def _assert_loaded(locator):
    expect(locator).to_be_visible()
    locator.scroll_into_view_if_needed()
    expect(locator).to_have_js_property("complete", True)
    assert locator.evaluate("image => image.naturalWidth > 0")


def _workflow(page, name: str, output: str, photo: bool) -> tuple[str, str]:
    headers = csrf_headers(page)
    made = page.request.post("/api/core/processes", headers=headers, data={"name": name})
    assert made.status == 201, made.text()
    pid = made.json()["id"]
    step = page.request.post(
        f"/api/core/processes/{pid}/steps",
        headers=headers,
        data={"name": "Bottle", "step_number": 1, "outputs": [{"name": output, "quantity": 1, "unit": "bottles"}]},
    )
    assert step.status == 201, step.text()
    if photo:
        upload = page.request.put(
            f"/api/core/processes/{pid}/product-image",
            headers=headers,
            multipart={"file": {"name": "gin.jpg", "mimeType": "image/jpeg", "buffer": _photo()}},
        )
        assert upload.status == 200, upload.text()
    return pid, step.json()["id"]


def _make_batch(page, pid: str, output: str) -> str:
    """Run the workflow once: its final step makes a lot of ``output``. Returns the lot id."""
    headers = csrf_headers(page)
    batch = page.request.post("/api/core/executions", headers=headers, data={"process_id": pid})
    assert batch.status == 201, batch.text()
    eid = batch.json()["id"]
    step_id = page.request.get(f"/api/core/executions/{eid}").json()["execution_steps"][0]["id"]
    done = page.request.post(
        f"/api/core/executions/{eid}/steps/{step_id}/complete",
        headers=headers,
        data={"actual_inputs": [], "actual_outputs": [{"name": output, "quantity": 100, "unit": "bottles"}]},
    )
    assert done.status == 200, done.text()
    items = page.request.get("/api/core/inventory?type=final_product").json()["inventory_items"]
    return next(i["id"] for i in items if i["name"] == output)


@pytest.fixture()
def world(browser, app_url, fresh_user):
    """An NZ Alcohol org: a gin with a photo (batch-made, sold and partly returned two months
    back) and a vodka without one (a lot with no recorded batch)."""
    from app.core.db import db_session
    from app.core.db.models.inventory_item import InventoryType
    from app.core.db.models.user import UserRole
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
    from app.core.db.repositories.inventory_repo import InventoryRepository
    from app.features.compliant.models import ComplianceProfile
    from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
    from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
    from app.features.crm.models.sales_return import SalesReturn
    from app.features.crm.models.xero_invoice import XeroInvoice

    tag = uuid.uuid4().hex[:6]
    gin, vodka = f"E2E Photo Gin {tag}", f"E2E Plain Vodka {tag}"
    user = fresh_user(UserRole.ADMIN)
    org_id = uuid.UUID(user["org_id"])
    db = db_session()
    FeatureSubscriptionRepository(db).grant(org_id, "compliant")
    db.add(
        ComplianceProfile(
            org_id=org_id,
            enabled=True,
            settings={
                "alcohol_product_types": ["spirits"],
                "excise_frequency": "monthly",
                "excise_tracking_from": _months_back(2).isoformat(),
            },
        )
    )
    for name in (gin, vodka):
        db.add(
            AlcoholProductProfile(
                org_id=org_id,
                inventory_name=name,
                product_type="spirits",
                pack_volume_ml=Decimal("700"),
                abv_percent=Decimal("44"),
                excise_category="gin",
            )
        )
    db.commit()

    context = browser.new_context(base_url=app_url, ignore_https_errors=True, viewport={"width": 1440, "height": 900})
    page = context.new_page()
    attach_probe(page)
    login_through_ui(page, user["email"], user["password"])
    page.goto("/compliant/nz-alcohol/customs/settings")
    gin_pid, _ = _workflow(page, f"Photo gin {tag}", gin, photo=True)
    _workflow(page, f"Plain vodka {tag}", vodka, photo=False)
    gin_lot = uuid.UUID(_make_batch(page, gin_pid, gin))
    InventoryRepository(db).create_inventory_item(
        org_id=org_id, name=vodka, quantity="24", unit="bottles", inventory_type=InventoryType.FINAL_PRODUCT.value
    )

    sold_on = _months_back(2) + timedelta(days=9)
    invoice = XeroInvoice(
        org_id=org_id,
        xero_invoice_id=f"inv-{uuid.uuid4()}",
        xero_tenant_id="e2e",
        invoice_type="ACCREC",
        status="AUTHORISED",
        invoice_number="INV-E2E-PHOTO",
        date=sold_on,
    )
    db.add(invoice)
    db.flush()
    db.add(
        SalesFifoAllocation(
            org_id=org_id,
            xero_invoice_id=invoice.xero_invoice_id,
            xero_line_key="l1",
            inventory_item_id=gin_lot,
            product_name=gin,
            quantity=Decimal("12"),
            unit="bottles",
        )
    )
    db.add(
        SalesReturn(
            org_id=org_id,
            product_name=gin,
            quantity=Decimal("2"),
            unit="bottles",
            condition="resaleable",
            received_on=sold_on + timedelta(days=5),
            original_lot_id=gin_lot,
            resulting_lot_id=gin_lot,
        )
    )
    db.commit()
    yield {"page": page, "gin": gin, "vodka": vodka}
    context.close()


def _placeholder_only(frame):
    expect(frame).to_be_visible()
    expect(frame.locator("img")).to_have_count(0)


def test_ac6_customs_settings_show_the_photo_or_the_placeholder(world):
    page, gin, vodka = world["page"], world["gin"], world["vodka"]
    page.goto("/compliant/nz-alcohol/customs/settings")
    cards = page.locator("[data-excise-products] .customs-product")
    gin_card = cards.filter(has_text=gin)
    _assert_loaded(gin_card.locator(".product-image img"))
    _placeholder_only(cards.filter(has_text=vodka).locator(".product-image"))
    assert_clean_page(page)


def test_ac9_excise_entry_shows_the_photo_on_its_breakdown_and_return(world):
    page, gin = world["page"], world["gin"]
    page.goto("/compliant/nz-alcohol/customs")
    page.locator("[data-excise-draft] .customs-entry-head").first.wait_for()
    breakdown = page.locator("details.customs-breakdown")
    breakdown.locator("summary").click()
    _assert_loaded(breakdown.locator("h4", has_text=gin).locator(".product-image img"))
    returned = page.locator("[data-excise-returns] li", has_text=gin)
    expect(returned).to_contain_text("2 bottles")
    _assert_loaded(returned.locator(".product-image img"))
    assert_clean_page(page)


def test_ac10_stock_rows_follow_each_lots_recorded_batch(world):
    page, gin, vodka = world["page"], world["gin"], world["vodka"]
    page.goto("/compliant/nz-alcohol/customs/stock")
    rows = page.locator("[data-stock-places] .customs-place__list li")
    rows.first.wait_for()
    _assert_loaded(rows.filter(has_text=gin).locator(".product-image img"))
    _placeholder_only(rows.filter(has_text=vodka).locator(".product-image"))
    assert_clean_page(page)


def test_ac6_np3_summary_lists_the_products_in_the_pack(world):
    page, gin, vodka = world["page"], world["gin"], world["vodka"]
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/compliant/nz-alcohol/food-safety")
    section = page.get_by_role("region", name="Products in this pack")
    expect(section).to_be_visible()
    _assert_loaded(section.locator(".np3-product", has_text=gin).locator("img"))
    _placeholder_only(section.locator(".np3-product", has_text=vodka).locator(".product-image"))
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert_clean_page(page)
