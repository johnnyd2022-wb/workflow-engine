"""The Excise entry page says which late removals its totals leave out, and which need setup first."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from app.core.db.models.inventory_item import InventoryItem
from app.features.compliant.models.excise import ExciseLodgement
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice import XeroInvoice
from tests.e2e.source_to_sale.conftest import PRODUCT

pytestmark = pytest.mark.e2e

THIS_MONTH = date.today().replace(day=1)
LAST_MONTH = (THIS_MONTH - timedelta(days=1)).replace(day=1)
MONTH_BEFORE = (LAST_MONTH - timedelta(days=1)).replace(day=1)


def _lodged(db, org_id, start, adjustments=()):
    db.add(
        ExciseLodgement(
            org_id=org_id,
            period_start=start,
            period_end=(start + timedelta(days=31)).replace(day=1) - timedelta(days=1),
            lodged_on=THIS_MONTH,
            created_at=datetime.combine(THIS_MONTH, time()) - timedelta(days=1),
            nil_return=False,
            snapshot={"lines": [], "problems": [], "returns": [], "adjustments": list(adjustments)},
        )
    )


def _late_sale(db, org_id, lot, number, quantity):
    invoice = XeroInvoice(
        org_id=org_id,
        xero_invoice_id=str(uuid4()),
        xero_tenant_id="scenario",
        invoice_number=number,
        invoice_type="ACCREC",
        status="AUTHORISED",
        date=LAST_MONTH + timedelta(days=9),
    )
    db.add(invoice)
    db.flush()
    db.add(
        SalesFifoAllocation(
            org_id=org_id,
            xero_invoice_id=invoice.xero_invoice_id,
            xero_line_key="L1",
            inventory_item_id=lot.id,
            product_name=lot.name,
            quantity=Decimal(quantity),
            unit="bottles",
        )
    )


@pytest.fixture
def late_removals(alcohol_scenario):
    """Last month is lodged; a sale made in it was recorded since, and so was one from a batch with no ABV."""
    db, org_id, repo = (alcohol_scenario[key] for key in ("db", "org_id", "repo"))
    gin = db.query(InventoryItem).filter_by(id=alcohol_scenario["final"].id).one()
    no_abv = repo.create_inventory_item(
        org_id,
        PRODUCT,
        "10",
        "bottles",
        "final_product",
        supplier_batch_number="NO-ABV",
        source_output_id=gin.source_output_id,
    )
    alike = {"product": PRODUCT, "belongs_to": MONTH_BEFORE.isoformat(), "belongs_to_label": "the month before"}
    _lodged(
        db,
        org_id,
        LAST_MONTH,
        [
            {**alike, "reference": "INV-1", "date": MONTH_BEFORE.isoformat(), "quantity": "2", "lal": "0.616"},
            {
                **alike,
                "reference": "Cellar tasting",
                "date": MONTH_BEFORE.isoformat(),
                "quantity": "1",
                "lal": "0.308",
                "frozen_basis": {"duty": "19.74"},
            },
        ],
    )
    db.flush()
    _late_sale(db, org_id, gin, "INV-LATE", "2")
    _late_sale(db, org_id, no_abv, "INV-NO-ABV", "1")
    db.commit()
    return alcohol_scenario


def _open(page, start):
    page.goto(f"/compliant/nz-alcohol/customs?period={start.isoformat()}")
    summary = page.get_by_text("Where these figures come from")
    summary.click()
    return page.locator(".customs-breakdown li")


@pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["mobile", "laptop", "desktop"])
def test_the_page_says_what_the_totals_leave_out_and_what_needs_setup(late_removals, size):
    page = late_removals["page"]
    page.set_viewport_size({"width": size[0], "height": size[1]})
    carried = _open(page, THIS_MONTH)
    notice = page.locator("[data-excise-late]")
    expect(notice).to_contain_text("Not in these totals: 1 removal (0.616 LAL) from a period already lodged.")
    expect(carried.filter(has_text="INV-LATE")).to_contain_text("Not in the totals.")
    expect(carried.filter(has_text="INV-NO-ABV")).to_contain_text("Not in the totals: no ABV recorded")
    expect(page.locator(".customs-attention")).to_contain_text("No ABV recorded for this batch or product (1 removal")
    expect(page.get_by_text("Customs still needs a nil return")).to_have_count(0)
    expect(page.locator(".customs-breakdown")).not_to_contain_text("null")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_each_carried_removal_says_whether_it_is_in_the_totals(late_removals):
    """A tasting brings the duty recorded when it left, so it is in; a sale isn't. The lodged page says so too."""
    page = late_removals["page"]
    carried = _open(page, LAST_MONTH)
    expect(carried.filter(has_text="Cellar tasting")).to_contain_text("Included in the totals.")
    expect(carried.filter(has_text="INV-1")).to_contain_text("Not in the totals.")
    expect(page.locator("[data-excise-late]")).to_contain_text("1 removal (0.616 LAL)")
