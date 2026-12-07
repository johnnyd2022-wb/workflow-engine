"""A phone count explains a shortfall and changes the excise draft once."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from playwright.sync_api import expect

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.stock_location import StockLocation
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.modules.nz_alcohol import excise
from app.features.inventory.stocktake import LOSS_PLACE
from tests.e2e.conftest import csrf_headers
from tests.e2e.source_to_sale.conftest import BATCH, PRODUCT

pytestmark = pytest.mark.e2e


def test_stocktake_shows_lodged_lal_when_the_historical_output_is_unknown(alcohol_scenario):
    page, db, org_id = (alcohol_scenario[key] for key in ("page", "db", "org_id"))
    previous_month_end = date.today().replace(day=1) - timedelta(days=1)
    db.add(
        ExciseLodgement(
            org_id=org_id,
            period_start=previous_month_end.replace(day=1),
            period_end=previous_month_end,
            lodged_on=date.today(),
            snapshot={"lines": [{"product": PRODUCT, "lal": "1.7"}]},
        )
    )
    db.commit()
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/core/stocktake")
    page.get_by_role("button", name="Start stocktake").click()
    row = page.locator("[data-st-recon-rows] tr", has_text="output unknown")
    expect(row).to_contain_text(PRODUCT)
    expect(row.locator("[data-label='Lodged LAL']")).to_have_text("1.7")
    assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")


def test_customs_move_offers_the_physical_place_and_keeps_writeoffs_out(alcohol_scenario):
    page, db, org_id, final = (alcohol_scenario[key] for key in ("page", "db", "org_id", "final"))
    real = StockLocation(org_id=org_id, name=LOSS_PLACE, inside_licensed_area=True)
    sink = StockLocation(org_id=org_id, name="Written off on stocktake")
    db.add_all([real, sink])
    db.commit()
    written_off, _ = InventoryRepository(db).move_lot(org_id, final.id, "5", sink.id, date.today())
    sink.system_kind = "stocktake_loss"
    db.commit()

    page.goto("/compliant/nz-alcohol/customs/stock")
    destinations = page.get_by_role("combobox", name="Move to")
    expect(destinations.get_by_role("option", name=LOSS_PLACE)).to_have_count(1)
    expect(destinations.get_by_role("option", name=sink.name)).to_have_count(0)
    items = page.get_by_role("combobox", name="Stock to move")
    expect(items.get_by_role("option")).to_have_count(1)
    assert items.input_value() != str(written_off.id)

    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/core/stocktake")
    position = page.locator("[data-st-position]")
    expect(position).to_contain_text(PRODUCT)
    expect(position).not_to_contain_text(sink.name)
    figure_cells = position.get_by_role("row", name=PRODUCT, exact=False).locator("td.st-num")
    expect(figure_cells).to_have_count(2)
    quantity, measure = figure_cells.all()
    quantity_box = quantity.bounding_box()
    measure_box = measure.bounding_box()
    assert measure_box["y"] >= quantity_box["y"] + quantity_box["height"]


def test_customs_visit_count_split_and_reconciliation_on_phone(alcohol_scenario):
    world = alcohol_scenario
    page, db, org_id = world["page"], world["db"], world["org_id"]
    car = StockLocation(org_id=org_id, name="Rep car", inside_licensed_area=False)
    db.add(car)
    db.commit()
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/core/stocktake")
    page.get_by_role("button", name="Customs is here").click()
    line = page.locator(".st-line", has_text=BATCH)
    expect(line).to_be_visible()
    line.get_by_role("spinbutton", name=f"Counted {PRODUCT} {BATCH}").fill("43")
    line.get_by_role("button", name="Save", exact=True).click()
    expect(line).to_contain_text("Difference to resolve")
    expect(page.get_by_role("button", name="Finish stocktake")).to_be_hidden()
    line.get_by_role("combobox", name="Reason").select_option("found_elsewhere")
    line.get_by_role("spinbutton", name="Quantity").fill("4")
    line.get_by_role("combobox", name="Place").select_option(str(car.id))
    line.get_by_role("button", name="Split across another reason").click()
    line.get_by_role("combobox", name="Reason").nth(1).select_option("broken")
    line.get_by_role("spinbutton", name="Quantity").nth(1).fill("3")
    line.get_by_role("textbox", name="Note").nth(1).fill("Dropped three bottles during count")
    line.get_by_role("button", name="Resolve", exact=True).click()
    expect(line).to_contain_text("Resolved")
    expect(line).to_contain_text("Rep car")
    expect(line).to_contain_text("claim remission")
    page.get_by_role("button", name="Finish stocktake").click()
    expect(page.locator("[data-st-count-summary]")).to_contain_text("Finished")

    listing = page.request.get("/api/core/stocktakes").json()
    counted = listing["stocktakes"][0]
    reconciliation = page.request.get(f"/api/core/stocktakes/{counted['id']}/reconciliation")
    assert reconciliation.status == 200
    (product,) = reconciliation.json()["products"]
    assert product["variance"] == "-7" and product["explained"] == "-7"
    snapshot = page.request.get(f"/api/core/stocktakes/{counted['id']}").json()
    finished_line = next(row for row in snapshot["lines"] if row["batch"] == BATCH)
    repeated = page.request.post(
        f"/api/core/stocktakes/{counted['id']}/lines/{finished_line['id']}/resolve",
        data={"reasons": [{"reason": "broken", "quantity": "7"}]},
        headers=csrf_headers(page),
    )
    assert repeated.status == 400

    db.expire_all()
    assert db.get(InventoryItem, world["final"].id).quantity == Decimal("43")
    moved = db.query(InventoryItem).filter(InventoryItem.org_id == org_id, InventoryItem.location_id == car.id).one()
    assert moved.quantity == Decimal("4")
    draft = excise.draft(db, org_id, date.today().replace(day=1), "monthly", today=date.today())
    assert draft["total_lal"] == "1.232"  # four x 700mL x 44%; breakage pending remission excluded
    assert draft["total_duty"] == "78.97"
    assert [(r["kind"], r["quantity"]) for r in draft["lines"][0]["removals"]] == [("moved_out", "4")]
    # A completed count remains an audit record, rather than allowing another resolution.
    response = page.request.get("/api/core/stock-position")
    assert response.status == 200
    assert sum(
        Decimal(lot["quantity"])
        for place in response.json()["places"]
        for lot in place["lots"]
        if lot["name"] == PRODUCT
    ) == Decimal("47")
