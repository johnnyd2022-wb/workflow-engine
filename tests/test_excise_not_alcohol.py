"""A product a person marks "Not alcohol" owes nothing and stops no entry, but each entry names it
(WB EXCISE-NOT-ALCOHOL)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date
from decimal import Decimal

import pytest

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.stock_location import StockTransfer
from app.core.domain.library_stock import library_output_id
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.models.not_alcohol_product import NotAlcoholProduct
from app.features.compliant.modules.nz_alcohol import excise, sales_excise
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from tests.product_outputs import output_for
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_excise import GIN, world  # noqa: F401

BOX = "Gift box - final product"
SEPTEMBER, OCTOBER, NOVEMBER = date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1)
SOLD, TODAY = date(2026, 9, 10), date(2026, 12, 20)
URL = "/api/compliant/nz-alcohol/excise/products"


@pytest.fixture
def shop(world):
    """September: 2 bottles of gin and 3 gift boxes sold from the licensed area."""
    world["sell"](world["lot"]("G1", 10), 2, SOLD, "INV-GIN")
    box = world["lot"]("B1", 10, abv=None, name=BOX)
    world["sell"](box, 3, SOLD, "INV-BOX")
    return {**world, "box": box, "output": output_for(world["db"], world["org"].id, BOX)}


def _mark(shop, on=True, output=None, **more):
    body = {"output_id": str(output or shop["output"]), "not_alcohol": on, **more}
    answer = shop["client"].put(f"{URL}/not-alcohol", json=body)
    shop["db"].expire_all()
    return answer


def _draft(shop, start=SEPTEMBER):
    return excise.draft(shop["db"], shop["org"].id, start, "monthly", today=TODAY)


def _lodge(shop, start=SEPTEMBER):
    excise.lodge(shop["db"], shop["org"].id, start, "monthly", start, None, None, today=TODAY)
    shop["db"].commit()


def _left_out(draft):
    return [(p["quantity"], [r["reference"] for r in p["removals"]]) for p in draft["not_alcohol"]]


def _setup(shop, **values):
    profile = AlcoholProductProfile(
        org_id=shop["org"].id, inventory_name=BOX, output_id=shop["output"], product_type="spirits", **values
    )
    shop["db"].add(profile)
    shop["db"].commit()
    return profile


def test_marking_a_product_lets_its_month_be_lodged_and_the_entry_names_it(shop):
    before = _draft(shop)
    assert [(p["reason"], p["can_mark_not_alcohol"]) for p in before["problems"]] == [
        ("Not set up as an excise product", True)
    ]
    assert _mark(shop).status_code == 200

    after = _draft(shop)
    assert after["problems"] == [] and after["entry"]["complete"]
    assert after["entry"]["lines"] == before["entry"]["lines"]  # the gin's own line, and nothing for the box
    assert _left_out(after) == [("3", ["INV-BOX"])]
    _lodge(shop)
    assert _left_out(_draft(shop)) == [("3", ["INV-BOX"])]  # kept in what was lodged


def test_a_month_of_only_marked_products_is_a_nil_return(world):
    world["sell"](world["lot"]("B1", 10, abv=None, name=BOX), 3, SOLD)
    shop = {**world, "output": output_for(world["db"], world["org"].id, BOX)}
    _mark(shop)
    _lodge(shop)
    assert _draft(shop)["nil_return"] is True


def test_undoing_the_mark_brings_the_problem_back(shop):
    _mark(shop)
    assert _mark(shop, on=False).status_code == 200
    draft = _draft(shop)
    assert [p["reason"] for p in draft["problems"]] == ["Not set up as an excise product"]
    assert draft["not_alcohol"] == []


def test_undoing_it_after_lodging_carries_what_was_left_out_to_the_next_entry_once(shop):
    db, org = shop["db"], shop["org"]
    _mark(shop)
    _lodge(shop)
    (lodged,) = db.query(ExciseLodgement).filter_by(org_id=org.id)
    snapshot = dict(lodged.snapshot)
    assert _draft(shop, OCTOBER)["adjustments"] == [] and _draft(shop, OCTOBER)["not_alcohol"] == []

    _mark(shop, on=False)
    (problem,) = _draft(shop, OCTOBER)["problems"]
    assert problem["removals"] == 1
    _setup(shop, pack_volume_ml=Decimal("700"), abv_percent=Decimal("40"), customs_product_code="2208.50.00")
    (carried,) = _draft(shop, OCTOBER)["adjustments"]
    assert (carried["reference"], carried["belongs_to"], carried["lal"]) == ("INV-BOX", "2026-09-01", "0.84")
    assert carried["was_not_alcohol"]

    _lodge(shop, OCTOBER)
    assert _draft(shop, NOVEMBER)["adjustments"] == []
    db.refresh(lodged)
    assert lodged.snapshot == snapshot


def test_a_late_sale_of_a_marked_product_is_named_on_one_later_entry(shop):
    _mark(shop)
    _lodge(shop)
    shop["sell"](shop["box"], 1, SOLD, "INV-LATE")
    shop["sell"](shop["box"], 2, OCTOBER, "INV-OCT")
    october = _draft(shop, OCTOBER)
    assert october["problems"] == [] and october["adjustments"] == []
    ((quantity, references),) = _left_out(october)
    assert quantity == "3" and sorted(references) == ["INV-LATE", "INV-OCT"]
    _lodge(shop, OCTOBER)
    assert _draft(shop, NOVEMBER)["not_alcohol"] == []


def test_marking_clears_a_late_sale_that_stops_the_next_entry(world):
    shop = {**world, "output": output_for(world["db"], world["org"].id, BOX)}
    _lodge(shop)
    shop["sell"](shop["lot"]("B1", 10, abv=None, name=BOX), 1, SOLD, "INV-LATE")
    assert len(_draft(shop, OCTOBER)["problems"]) == 1
    _mark(shop)
    october = _draft(shop, OCTOBER)
    assert october["problems"] == [] and _left_out(october) == [("1", ["INV-LATE"])]


def test_the_mark_covers_the_products_library_stock_and_nothing_with_the_same_name(shop):
    db, org = shop["db"], shop["org"]
    rest = shop["lot"]("B2", 5, abv=None, name=BOX)
    rest.source_output_id = library_output_id(shop["output"])
    twin = shop["lot"]("B3", 5, abv=None, name=BOX)
    twin.source_output_id = None
    db.commit()
    shop["sell"](rest, 1, SOLD, "INV-REST")
    shop["sell"](twin, 1, SOLD, "INV-TWIN")
    _mark(shop)
    draft = _draft(shop)
    assert org.id and [p["removals"] for p in draft["problems"]] == [1]  # the one that isn't this product
    ((quantity, references),) = _left_out(draft)
    assert quantity == "4" and sorted(references) == ["INV-BOX", "INV-REST"]


@pytest.mark.parametrize(
    "values",
    [
        {"abv_percent": Decimal("40")},
        {"customs_product_code": "99.45.35A", "abv_percent": Decimal("0"), "pack_volume_ml": Decimal("1")},
        {"excise_category": "gin"},
    ],
    ids=["strength", "tariff-item", "product-type"],
)
def test_a_product_set_up_as_alcohol_is_refused_until_its_setup_is_cleared(shop, values):
    _setup(shop, **values)
    refused = _mark(shop)
    assert refused.status_code == 409 and "Customs settings" in refused.get_json()["error"]
    assert not refused.get_json()["needs_confirmation"]
    blank = {field: None for field in ("excise_category", "pack_volume_ml", "abv_fallback", "tariff_item")}
    (row,) = [p for p in shop["client"].get(URL).get_json()["products"] if p["output_id"] == str(shop["output"])]
    cleared = {"output_id": row["output_id"], **blank, "seen": {field: row[field] for field in blank}}
    assert shop["client"].put(URL, json=cleared).status_code == 200
    assert _mark(shop).status_code == 200
    assert _draft(shop)["problems"] == []


def test_a_product_with_a_batch_strength_is_refused_and_one_added_later_is_a_problem(shop):
    rum = shop["lot"]("R1", 5, abv="40", name="Rum - final product")
    shop["db"].commit()
    assert _mark(shop, output=rum.source_output_id).status_code == 409
    assert _mark(shop, output=output_for(shop["db"], shop["org"].id, GIN)).status_code == 409

    _mark(shop)
    shop["sell"](shop["lot"]("B4", 5, abv="40", name=BOX), 1, SOLD, "INV-STRONG")
    draft = _draft(shop)
    assert [p["reason"] for p in draft["problems"]] == ["Marked as not alcohol, but a batch records 40% ABV"]
    assert not draft["problems"][0]["can_mark_not_alcohol"]
    assert _left_out(draft) == [("3", ["INV-BOX"])]


def test_a_product_declared_on_a_lodged_entry_asks_again_and_leaves_the_entry_alone(shop):
    """The workaround people had: a false line. Clearing it and marking the product fixes the next entries only."""
    db = shop["db"]
    workaround = {"customs_product_code": "99.45.35A", "abv_percent": Decimal("0"), "pack_volume_ml": Decimal("1")}
    profile = _setup(shop, **workaround)
    _lodge(shop)
    lodged = _draft(shop)
    assert "99.45.35A" in {line["tariff_item"] for line in lodged["lines"]}
    db.refresh(profile)
    profile.customs_product_code = None
    db.commit()

    asked = _mark(shop)
    assert asked.status_code == 409 and asked.get_json()["needs_confirmation"]
    assert "September 2026" in asked.get_json()["error"]
    assert db.query(NotAlcoholProduct).filter_by(org_id=shop["org"].id).count() == 0
    assert _mark(shop, confirmed=True).status_code == 200
    assert _draft(shop)["lines"] == lodged["lines"]


def test_settings_say_who_marked_it_and_when_and_refuse_a_setup_until_it_is_undone(shop):
    db, org = shop["db"], shop["org"]
    _mark(shop)
    rows = {p["output_id"]: p for p in shop["client"].get(URL).get_json()["products"]}
    mark = rows[str(shop["output"])]["not_alcohol"]
    assert mark["marked_by"] and mark["marked_at"]
    assert rows[str(output_for(db, org.id, GIN))]["not_alcohol"] is None
    body = {"output_id": str(shop["output"]), "excise_category": "gin", "pack_volume_ml": "700"}
    assert shop["client"].put(URL, json=body).status_code == 409
    _mark(shop, on=False)
    assert shop["client"].put(URL, json=body).status_code == 200
    log = db.query(AuditLog).filter_by(org_id=org.id, entity="compliance_not_alcohol_product")
    assert sorted(row.action for row in log) == ["create", "delete"]


def test_only_a_product_of_this_business_can_be_marked(shop):
    assert _mark(shop, output="6f9d0a4e-3c1f-4c55-9f0e-0d1f5a2b7c11").status_code == 400


def test_the_sales_estimate_leaves_it_out_and_names_it(shop):
    db, org = shop["db"], shop["org"]
    for name, reference, units in ((GIN, "INV-GIN", "2"), (BOX, "INV-BOX", "3")):
        invoice = db.query(XeroInvoice).filter_by(org_id=org.id, invoice_number=reference).one()
        db.add_all(
            [
                ProductMapping(
                    org_id=org.id,
                    biz_e_product_name=name,
                    biz_e_source_output_id=output_for(db, org.id, name),
                    xero_description_pattern=reference,
                    match_type="exact",
                ),
                XeroInvoiceLineItem(
                    org_id=org.id,
                    invoice_id=invoice.id,
                    xero_line_item_id="l1",
                    description=reference,
                    quantity=Decimal(units),
                ),
            ]
        )
    db.commit()
    try:
        report = sales_excise.month_report(db, org.id, SEPTEMBER, today=TODAY)
        assert "Not set up as an excise product" in [p["reason"] for p in report["problems"]]
        _mark(shop)
        after = sales_excise.month_report(db, org.id, SEPTEMBER, today=TODAY)
        assert after["problems"] == [] and after["totals"] == report["totals"]
        assert [p["units"] for p in after["not_alcohol"]] == ["3"]
        assert [(r["units"], r["sales"]) for r in after["rows"]] == [("2", 1)]
    finally:
        db.rollback()
        db.query(XeroInvoiceLineItem).filter_by(org_id=org.id).delete()
        db.query(ProductMapping).filter_by(org_id=org.id).delete()
        db.commit()


@pytest.mark.parametrize("marked", [False, True])
def test_only_a_marked_product_without_a_strength_skips_the_site_licence_advice(shop, marked):
    from app.features.compliant.modules.nz_alcohol.production_checks import NZAlcoholProductionChecks

    _setup(shop, pack_volume_ml=Decimal("700"))
    if marked:
        assert _mark(shop).status_code == 200
    is_alcohol = NZAlcoholProductionChecks._is_alcohol
    assert is_alcohol(shop["db"], shop["org"].id, shop["output"]) is not marked
    assert is_alcohol(shop["db"], shop["org"].id, output_for(shop["db"], shop["org"].id, GIN))


# --- a sale changed after its entry was lodged (with EXCISE-LATE-GAPS) ---------------------------


def _change(shop, invoice, quantity):
    """The invoice line edited after lodging: its stock is put back and taken again in a new record; 0 voids it."""
    db = shop["db"]
    db.query(SalesFifoAllocation).filter_by(org_id=shop["org"].id, xero_invoice_id=invoice.xero_invoice_id).delete()
    if quantity:
        db.add(
            SalesFifoAllocation(
                org_id=shop["org"].id,
                xero_invoice_id=invoice.xero_invoice_id,
                xero_line_key="l1",
                inventory_item_id=shop["box"].id,
                product_name=BOX,
                quantity=Decimal(quantity),
                unit="bottles",
            )
        )
    else:
        db.query(XeroInvoice).filter_by(id=invoice.id).update({"status": "VOIDED"})
    db.commit()


def _box_sale(shop):
    return shop["db"].query(XeroInvoice).filter_by(org_id=shop["org"].id, invoice_number="INV-BOX").one()


CHANGES = pytest.mark.parametrize("quantity", [5, 1, 0], ids=["raised", "cut", "voided"])


@CHANGES
def test_a_marked_products_sale_changed_after_lodging_owes_nothing_and_is_no_credit(shop, quantity):
    _mark(shop)
    _lodge(shop)
    _change(shop, _box_sale(shop), quantity)
    october = _draft(shop, OCTOBER)
    assert (october["problems"], october["adjustments"], october["returns"]) == ([], [], [])
    assert october["total_duty"] == "0" and october["entry"]["complete"]
    assert _left_out(october) == ([(str(quantity), ["INV-BOX"])] if quantity else [])


def _declared_then_marked(shop, **setup):
    """September declared the 3 boxes under ``setup``; then the setup was cleared and the product marked."""
    profile = _setup(shop, pack_volume_ml=Decimal("700"), customs_product_code="2208.50.00", **setup)
    _lodge(shop)
    shop["db"].refresh(profile)
    profile.customs_product_code = profile.abv_percent = None
    shop["db"].commit()
    assert _mark(shop, confirmed=True).status_code == 200


@CHANGES
def test_a_sale_declared_as_alcohol_before_the_mark_can_still_be_a_credit(shop, quantity):
    """Duty may have been paid on it, so fewer units now is a possible credit; more units owe nothing."""
    _declared_then_marked(shop, abv_percent=Decimal("40"))
    lodged = _draft(shop)
    _change(shop, _box_sale(shop), quantity)
    october = _draft(shop, OCTOBER)
    assert october["problems"] == [] and october["adjustments"] == [] and october["total_duty"] == "0"
    if quantity > 3:
        assert october["returns"] == [] and _left_out(october) == [("2", ["INV-BOX"])]  # only the extra
    else:
        (credit,) = october["returns"]
        assert (credit["kind"], credit["quantity"]) == ("sale_reduced", str(3 - quantity))
        assert Decimal(credit["lal"]) == Decimal("0.28") * (3 - quantity)
    _lodge(shop, OCTOBER)
    november = _draft(shop, NOVEMBER)
    assert november["returns"] == [] and november["not_alcohol"] == [] and november["adjustments"] == []
    assert _draft(shop)["lines"] == lodged["lines"]


@CHANGES
def test_a_sale_declared_with_no_alcohol_before_the_mark_is_never_a_credit(shop, quantity):
    """The old workaround: 0% under a tariff item. No duty was declared, so there is none to claim back."""
    _declared_then_marked(shop, abv_percent=Decimal("0"))
    _change(shop, _box_sale(shop), quantity)
    october = _draft(shop, OCTOBER)
    assert (october["problems"], october["adjustments"], october["returns"]) == ([], [], [])


@pytest.mark.parametrize(("strength", "listed"), [("40", 1), ("0", 0)], ids=["declared-alcohol", "declared-none"])
def test_a_marked_product_sent_back_is_a_possible_credit_only_if_alcohol_was_declared(shop, strength, listed):
    db, org = shop["db"], shop["org"]
    _declared_then_marked(shop, abv_percent=Decimal(strength))
    box = shop["box"]
    db.add(
        StockTransfer(
            org_id=org.id,
            from_item_id=box.id,
            to_item_id=box.id,
            quantity=1,
            unit="bottles",
            direction="in",
            occurred_on=OCTOBER,
        )
    )
    db.commit()
    assert len(_draft(shop, OCTOBER)["returns"]) == listed
