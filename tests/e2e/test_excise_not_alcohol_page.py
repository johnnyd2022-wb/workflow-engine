"""Marking a gift box "Not alcohol" where it stops the entry, seeing it named, and undoing it (WB EXCISE-NOT-ALCOHOL)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from playwright.sync_api import expect

from app.core.security.tenant_scope import unscoped
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice import XeroInvoice
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401 -- fixture re-export
from tests.e2e.test_excise_per_cca_page import BASE, _last_month, two_ccas, user  # noqa: F401 -- fixture re-export
from tests.product_outputs import output_for
from tests.test_crm import db, org  # noqa: F401 -- fixture re-export
from tests.test_crm import user as _member  # noqa: F401 -- fixture re-export

pytestmark = pytest.mark.e2e

BOX = "Two-bottle gift box"


@pytest.fixture()
def gift_boxes(org, db, two_ccas):  # noqa: F811
    """Three gift boxes sold from the distillery last month, next to its gin."""
    from app.core.db.models.inventory_item import InventoryItem
    from app.core.db.repositories.inventory_repo import InventoryRepository

    sold = db.query(SalesFifoAllocation).filter_by(org_id=org.id).one()
    with unscoped():
        gin = db.query(InventoryItem).filter_by(org_id=org.id, id=sold.inventory_item_id).one()
        lot = InventoryRepository(db).create_inventory_item(
            org_id=org.id,
            name=BOX,
            quantity="20",
            unit="units",
            inventory_type="final_product",
            supplier_batch_number="BOX1",
            extra_data={},
            site_id=gin.site_id,
            source_output_id=output_for(db, org.id, BOX, unit="units"),
        )
        invoice = XeroInvoice(
            org_id=org.id,
            xero_invoice_id=f"inv-{uuid.uuid4()}",
            xero_tenant_id="e2e",
            invoice_type="ACCREC",
            status="AUTHORISED",
            invoice_number="INV-BOX-1",
            date=_last_month() + timedelta(days=6),
        )
        db.add(invoice)
        db.flush()
        db.add(
            SalesFifoAllocation(
                org_id=org.id,
                xero_invoice_id=invoice.xero_invoice_id,
                xero_line_key="l1",
                inventory_item_id=lot.id,
                product_name=BOX,
                quantity=Decimal("3"),
                unit="units",
            )
        )
        db.commit()
    return lot


def test_marking_it_on_the_entry_lets_the_month_be_lodged_and_settings_can_undo_it(sales_page, gift_boxes):  # noqa: F811
    page = sales_page
    page.goto(f"{BASE}/compliant/nz-alcohol/customs?period={_last_month().isoformat()}")
    problem = page.locator(".customs-attention li", has_text=BOX)
    expect(problem).to_contain_text("Not set up as an excise product")

    problem.get_by_role("button", name=f"Mark {BOX} as not alcohol").click()
    sheet = page.get_by_role("dialog")
    expect(sheet).to_contain_text("Each entry still lists them")
    sheet.get_by_role("button", name="Cancel").click()
    expect(sheet).to_have_count(0)
    expect(problem).to_be_visible()  # asking changes nothing

    problem.get_by_role("button", name=f"Mark {BOX} as not alcohol").click()
    page.get_by_role("dialog").get_by_role("button", name="It’s not alcohol").click()
    left_out = page.locator("[data-excise-not-alcohol]")
    expect(left_out).to_contain_text(f"Left out as not alcohol: {BOX} (3 units).")
    expect(page.locator(".customs-attention")).to_have_count(0)
    page.get_by_role("button", name="Record as lodged for CCA-1").click()
    expect(page.locator(".customs-entry-head")).to_contain_text("Recorded as lodged")
    expect(left_out).to_be_visible()

    left_out.get_by_role("link", name="Change in Settings").click()
    card = page.locator(".customs-product", has_text=BOX)
    expect(card).to_contain_text("Left out of excise. Marked by")
    card.get_by_role("button", name=f"Undo not alcohol for {BOX}").click()
    expect(card.locator(".customs-chip")).to_contain_text("Needs product type")
    card.get_by_role("button", name=f"Mark {BOX} as not alcohol").click()
    page.get_by_role("dialog").get_by_role("button", name="It’s not alcohol").click()
    expect(card.locator(".customs-chip")).to_have_text("Not alcohol")
