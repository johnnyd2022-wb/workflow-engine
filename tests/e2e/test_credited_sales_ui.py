"""Batch matching asks whether a sale credited before it took any stock went out (CRM-MATCH-CREDITED-SALE)."""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from tests.e2e.test_crm_contact_sync_ui import client, sales_page  # noqa: F401
from tests.e2e.test_nameid_fifo_matching import org, user  # noqa: F401
from tests.product_outputs import declare_output
from tests.uuid_text import visible_uuids

pytestmark = pytest.mark.e2e


def _sale(db, org_id, mapping, number, units, credited, day=None, description="House gin"):
    invoice = XeroInvoice(
        org_id=org_id,
        xero_invoice_id=f"inv-{uuid4()}",
        xero_tenant_id="t",
        invoice_type="ACCREC",
        status="AUTHORISED",
        invoice_number=number,
        date=day or date.today(),
    )
    note = XeroCreditNote(
        org_id=org_id,
        xero_credit_note_id=f"cn-{uuid4()}",
        xero_tenant_id="t",
        status="AUTHORISED",
        date=day or date.today(),
        total=Decimal(1),
        allocated_invoice_ids=[invoice.xero_invoice_id],
    )
    db.add_all([invoice, note])
    db.flush()
    db.add_all(
        [
            XeroInvoiceLineItem(
                org_id=org_id,
                invoice_id=invoice.id,
                xero_line_item_id="l1",
                description=description,
                quantity=Decimal(units),
            ),
            XeroCreditNoteLine(
                org_id=org_id,
                credit_note_id=note.id,
                line_key="c1",
                quantity=Decimal(credited),
                units_per_line=1,
                product_mapping_id=mapping.id,
            ),
        ]
    )
    return invoice


@pytest.fixture
def credited(db, org):  # noqa: F811
    """500 bottles in stock, and two waiting sales of 100: one credited in full, the other for 40."""
    output = declare_output(db, org.id, "Gin 700ml")
    lot = InventoryRepository(db).create_inventory_item(
        org_id=org.id,
        name="Gin 700ml",
        quantity="500",
        unit="bottles",
        inventory_type="final_product",
        supplier_batch_number="B-1",
        source_output_id=output,
    )
    mapping = ProductMapping(
        org_id=org.id,
        biz_e_product_name="Gin 700ml",
        biz_e_source_output_id=output,
        xero_description_pattern="House gin",
        match_type="exact",
    )
    db.add(mapping)
    db.flush()
    _sale(db, org.id, mapping, "INV-FULL", 100, 100)
    _sale(db, org.id, mapping, "INV-PART", 100, 40)
    db.commit()
    return lot.id


def _in_stock(db, lot_id):
    db.expire_all()
    return Decimal(str(db.get(InventoryItem, lot_id).quantity))


@pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])
def test_a_person_says_what_went_out_and_can_change_it(sales_page, db, credited, size):  # noqa: F811
    page, errors = sales_page, []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto("https://crm.test/crm/matching")
    full, part = (page.locator(".mt-row", has_text=number) for number in ("INV-FULL", "INV-PART"))
    expect(full).to_contain_text("Credited: did it go out?")
    expect(part).to_contain_text("40 of 100 credited before any stock was taken.")
    expect(page.get_by_role("button", name="Credited, answered")).to_have_count(0)
    page.get_by_role("button", name="Re-run matching").first.click()
    expect(page.get_by_text("2 credited and waiting for your answer")).to_be_visible()
    assert _in_stock(db, credited) == 500

    full.get_by_role("button", name="None went out").click()
    expect(page.get_by_text("INV-FULL takes no stock.")).to_be_visible()
    part.get_by_role("button", name="Only 60 went out").click()
    expect(page.get_by_text("INV-PART matched to stock.")).to_be_visible()
    assert _in_stock(db, credited) == 440
    expect(page.locator(".mt-row")).to_have_count(0)

    page.get_by_role("button", name="Credited, answered").click()
    expect(page.locator(".mt-row")).to_have_count(2)
    full.get_by_role("button", name="Change to all 100 went out").click()
    expect(page.get_by_text("INV-FULL matched to stock.")).to_be_visible()
    expect(full).to_contain_text("All 100 went out")
    assert _in_stock(db, credited) == 340
    assert visible_uuids(page.content()) == []
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert errors == []
