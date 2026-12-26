"""The Excise entry page shows each late sale as a line in its totals, which need setup first, and which declared
sales have changed since. A person can leave a late sale out and put it back."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from app.core.db.models.inventory_item import InventoryItem
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.models.excise_credit_answer import ExciseCreditAnswer
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.services import sales_returns
from tests.e2e.source_to_sale.conftest import PRODUCT
from tests.product_outputs import output_for

pytestmark = pytest.mark.e2e

THIS_MONTH = date.today().replace(day=1)
LAST_MONTH = (THIS_MONTH - timedelta(days=1)).replace(day=1)
MONTH_BEFORE = (LAST_MONTH - timedelta(days=1)).replace(day=1)


def _lodged(db, org_id, start, adjustments=(), lines=()):
    db.add(
        ExciseLodgement(
            org_id=org_id,
            period_start=start,
            period_end=(start + timedelta(days=31)).replace(day=1) - timedelta(days=1),
            lodged_on=THIS_MONTH,
            created_at=datetime.combine(THIS_MONTH, time()) - timedelta(days=1),
            nil_return=False,
            snapshot={"lines": list(lines), "problems": [], "returns": [], "adjustments": list(adjustments)},
        )
    )


def _late_sale(db, org_id, lot, number, quantity, day=LAST_MONTH + timedelta(days=9)):
    invoice = XeroInvoice(
        org_id=org_id,
        xero_invoice_id=str(uuid4()),
        xero_tenant_id="scenario",
        invoice_number=number,
        invoice_type="ACCREC",
        status="AUTHORISED",
        date=day,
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
    return invoice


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
def test_the_page_says_what_the_totals_include_and_what_needs_setup(late_removals, size):
    page = late_removals["page"]
    page.set_viewport_size({"width": size[0], "height": size[1]})
    carried = _open(page, THIS_MONTH)
    notice = page.locator("[data-excise-late]")
    expect(notice).to_contain_text("These totals include 1 late sale")
    expect(notice).to_contain_text("$39.49 of duty is owed here.")  # 2 x 0.7 L x 44% x $64.10
    row = page.locator(".customs-entry-table tbody tr")
    expect(row).to_have_count(1)
    expect(row).to_contain_text("Late: INV-LATE")
    expect(row).to_contain_text("$39.49")
    expect(page.locator(".customs-tile--duty, .customs-summary__row--duty").filter(visible=True)).to_contain_text(
        "$39.49"
    )
    expect(carried.filter(has_text="INV-LATE")).to_contain_text("Included in the totals.")
    expect(carried.filter(has_text="INV-NO-ABV")).to_contain_text("Not in the totals: no ABV recorded")
    expect(page.locator(".customs-attention")).to_contain_text("No ABV recorded for this batch or product (1 removal")
    expect(page.get_by_text("Customs still needs a nil return")).to_have_count(0)
    expect(page.locator(".customs-breakdown")).not_to_contain_text("null")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_each_carried_removal_says_whether_it_is_in_the_totals(late_removals):
    """An entry lodged before late sales were added up: the tasting's duty is in its totals and the sale's isn't."""
    page = late_removals["page"]
    carried = _open(page, LAST_MONTH)
    expect(carried.filter(has_text="Cellar tasting")).to_contain_text("Included in the totals.")
    expect(carried.filter(has_text="INV-1")).to_contain_text("Not in the totals.")
    expect(page.locator("[data-excise-listed-only]")).to_contain_text("Not in these totals: 1 removal (0.616 LAL)")
    expect(page.locator("[data-excise-late]")).to_contain_text("These totals include 1 late removal")
    expect(page.get_by_role("button", name="Leave out")).to_have_count(0)  # the entry is locked


@pytest.mark.parametrize("size", [(390, 844), (1440, 900)], ids=["mobile", "desktop"])
def test_leaving_a_late_sale_out_and_putting_it_back(late_removals, size):
    page = late_removals["page"]
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto(f"/compliant/nz-alcohol/customs?period={THIS_MONTH.isoformat()}")
    late, left_out = page.locator("[data-excise-late]"), page.locator("[data-excise-left-out]")

    late.get_by_role("button", name="Leave out INV-LATE").click()
    sheet = page.get_by_role("dialog")
    expect(sheet).to_contain_text("Do this only if its duty has been paid another way")
    sheet.get_by_role("button", name="Cancel").click()
    expect(sheet).to_have_count(0)
    expect(late).to_be_visible()  # asking changes nothing

    late.get_by_role("button", name="Leave out INV-LATE").click()
    sheet.get_by_role("button", name="Leave it out").click()
    expect(sheet).to_be_visible()  # it needs a reason
    sheet.get_by_label("Why?").fill("Amended last month's entry")
    sheet.get_by_role("button", name="Leave it out").click()
    expect(left_out).to_contain_text("Left out of these totals: 1 late sale")
    expect(left_out).to_contain_text("Amended last month's entry")
    expect(late).to_have_count(0)
    expect(page.locator(".customs-entry-table")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    page.reload()
    left_out.get_by_role("button", name="Put back INV-LATE").click()
    expect(late).to_contain_text("$39.49 of duty is owed here.")
    expect(left_out).to_have_count(0)


@pytest.fixture
def changed_sales(alcohol_scenario):
    """Last month's lodged entry declared 6 bottles on each of two invoices. One is 9 bottles now, the other 4."""
    db, org_id = alcohol_scenario["db"], alcohol_scenario["org_id"]
    gin = db.query(InventoryItem).filter_by(id=alcohol_scenario["final"].id).one()
    removals = []
    for number, now in (("INV-MORE", "9"), ("INV-FEWER", "4")):
        invoice = _late_sale(db, org_id, gin, number, now)
        removals.append(
            {
                "kind": "sale",
                "invoice_id": invoice.xero_invoice_id,
                "item_id": str(gin.id),
                "date": invoice.date.isoformat(),
                "reference": number,
                "quantity": "6",
                "abv_percent": "44",
                "lal": "1.848",
            }
        )
    line = {
        "product": PRODUCT,
        "output_id": str(gin.source_output_id),
        "units": "12",
        "unit": "bottles",
        "lal": "3.696",
        "removals": removals,
    }
    _lodged(db, org_id, LAST_MONTH, lines=[line])
    db.commit()
    return alcohol_scenario


@pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["mobile", "laptop", "desktop"])
def test_a_changed_sale_shows_only_the_difference(changed_sales, size):
    page = changed_sales["page"]
    page.set_viewport_size({"width": size[0], "height": size[1]})
    carried = _open(page, THIS_MONTH)
    expect(carried.filter(has_text="INV-MORE")).to_contain_text(f"{PRODUCT}: 3 on")
    expect(carried.filter(has_text="INV-MORE")).to_contain_text(
        "This is only the extra: 6 of this sale were already declared."
    )
    expect(carried.filter(has_text="INV-FEWER")).to_have_count(0)
    smaller = page.locator("[data-excise-smaller-sales] li")
    expect(smaller).to_have_count(1)
    expect(smaller).to_contain_text("2 bottles fewer than the 6 declared · 0.616 LAL · INV-FEWER")
    expect(page.locator(".customs-credits")).to_contain_text("Nothing has been taken off this entry’s totals.")
    expect(page.locator("[data-excise-returns]")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.fixture
def sold_again(alcohol_scenario):
    """Six bottles were declared last month. Two came back, and three have been sold since."""
    db, org_id = alcohol_scenario["db"], alcohol_scenario["org_id"]
    gin = db.query(InventoryItem).filter_by(id=alcohol_scenario["final"].id).one()
    first = _late_sale(db, org_id, gin, "INV-FIRST", "6")
    db.flush()
    sale = db.query(SalesFifoAllocation).filter_by(org_id=org_id, xero_invoice_id=first.xero_invoice_id).one()
    removal = {
        "kind": "sale",
        "record": f"sale:{sale.id}",
        "invoice_id": first.xero_invoice_id,
        "item_id": str(gin.id),
        "date": first.date.isoformat(),
        "reference": "INV-FIRST",
        "quantity": "6",
        "abv_percent": "44",
        "lal": "1.848",
    }
    line = {"product": PRODUCT, "output_id": str(gin.source_output_id), "units": "6", "unit": "bottles", "lal": "1.848"}
    _lodged(db, org_id, LAST_MONTH, lines=[{**line, "removals": [removal]}])
    sales_returns.record_return(
        db, org_id, None, condition="resaleable", quantity="2", received_on=THIS_MONTH, allocation_id=sale.id
    )
    _late_sale(db, org_id, gin, "INV-AGAIN", "3", date.today())
    db.commit()
    yield alcohol_scenario
    db.rollback()
    for model in (ExciseCreditAnswer, SalesReturn):
        db.query(model).filter_by(org_id=org_id).delete()
    db.commit()


@pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["mobile", "laptop", "desktop"])
def test_returned_bottles_sold_again_owe_nothing_until_the_duty_is_claimed(sold_again, size):
    page = sold_again["page"]
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto(f"/compliant/nz-alcohol/customs?period={THIS_MONTH.isoformat()}")
    duty = page.locator(".customs-tile--duty, .customs-summary__row--duty").filter(visible=True)
    paid = page.locator("[data-excise-duty-paid]")
    expect(duty).to_contain_text("$19.74")  # 1 of the 3: 0.7 L x 44% x $64.10
    expect(paid).to_contain_text("Duty already paid, so not charged again")
    expect(paid.locator("li")).to_contain_text("2 bottles")
    expect(paid.locator("li")).to_contain_text("INV-AGAIN")
    expect(paid.locator("li")).to_contain_text("INV-FIRST")
    answer = page.get_by_role("group", name="Did you claim this duty back from Customs?")
    expect(answer.get_by_role("button", name="No, not claimed")).to_have_attribute("aria-pressed", "true")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    answer.get_by_role("button", name="Yes, claimed").click()
    expect(duty).to_contain_text("$59.23")  # all 3
    expect(paid).to_have_count(0)
    page.reload()
    expect(answer.get_by_role("button", name="Yes, claimed")).to_have_attribute("aria-pressed", "true")
    answer.get_by_role("button", name="No, not claimed").click()
    expect(duty).to_contain_text("$19.74")
    expect(paid).to_be_visible()


@pytest.fixture
def weak_drink(alcohol_scenario):
    """Three cans at 0.5% sold this month, with no tariff item, next to three bottles of gin."""
    db, org_id, repo = (alcohol_scenario[key] for key in ("db", "org_id", "repo"))
    gin = db.query(InventoryItem).filter_by(id=alcohol_scenario["final"].id).one()
    output_id = output_for(db, org_id, "Zero G&T", unit="cans")
    setup = AlcoholProductProfile(
        org_id=org_id,
        inventory_name="Zero G&T",
        output_id=output_id,
        product_type="spirits",
        pack_volume_ml=Decimal("250"),
        abv_percent=Decimal("0.5"),
        excise_category="spirit_drink",
    )
    db.add(setup)
    cans = repo.create_inventory_item(
        org_id,
        "Zero G&T",
        "10",
        "cans",
        "final_product",
        supplier_batch_number="ZERO-1",
        source_output_id=output_id,
        extra_data={"abv_percent": "0.5"},
        site_id=gin.site_id,
        location_id=gin.location_id,
    )
    _late_sale(db, org_id, gin, "INV-GIN", "3", date.today())
    _late_sale(db, org_id, cans, "INV-ZERO", "3", date.today())
    db.commit()
    yield {**alcohol_scenario, "cans": cans}
    db.rollback()
    db.query(SalesFifoAllocation).filter_by(org_id=org_id, inventory_item_id=cans.id).delete()
    db.query(AlcoholProductProfile).filter_by(org_id=org_id, output_id=output_id).delete()
    db.commit()


@pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["mobile", "laptop", "desktop"])
def test_a_drink_too_weak_for_excise_is_listed_and_a_mistyped_strength_stops_the_entry(weak_drink, size):
    page = weak_drink["page"]
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto(f"/compliant/nz-alcohol/customs?period={THIS_MONTH.isoformat()}")
    weak = page.locator("[data-excise-low-strength]")
    expect(weak).to_contain_text("Too weak for excise, so left out")
    expect(weak.locator("li")).to_contain_text("0.5% ABV · 3 cans")
    duty = page.locator(".customs-tile--duty, .customs-summary__row--duty").filter(visible=True)
    expect(duty).to_contain_text("$59.23")  # the gin alone
    expect(page.locator(".customs-attention")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    db = weak_drink["db"]
    setup = db.query(AlcoholProductProfile).filter_by(output_id=weak_drink["cans"].source_output_id).one()
    setup.abv_percent = Decimal("5")
    db.commit()
    page.reload()
    expect(page.locator(".customs-attention")).to_contain_text(
        "A batch records 0.5% ABV, but the product is set up at 5%. Correct one"
    )
    expect(weak).to_have_count(0)
