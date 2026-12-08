"""NAMEID-MARGINS: margins and sales totals per workflow output, never per product name.

Audit `.agents/reports/audit/name-as-id-2026-12.md` F3. A product is its workflow output id
(`InventoryItem.source_output_id`, `ProductMapping.biz_e_source_output_id`); library stock folds into
its bottles by `library_output_id`; a mapping with no output is its own, labelled row. Names are
display text, disambiguated ("Workflow – Output") and never replaced by an id.
"""

from __future__ import annotations

import re
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

from app.core.db.models.inventory_item import InventoryType
from app.core.db.models.step import Step
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.domain.library_stock import library_output_id
from app.features.crm.models.product_mapping import ProductMapping
from tests import test_costing_margins as margins_tests
from tests.costing_helpers import price
from tests.product_outputs import declare_output
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_costing_margins import API, GIN

world = margins_tests.world  # the margins fixture: one product, its mapping and Customs profile

D = Decimal
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def _report(world, month="2026-10", to=None):
    response = world["client"].get(f"{API}?from={month}&to={to or month}")
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _map(world, output_id, pattern, name=GIN):
    mapping = ProductMapping(
        org_id=world["org"].id,
        biz_e_product_name=name,
        biz_e_source_output_id=output_id,
        xero_description_pattern=pattern,
    )
    world["db"].add(mapping)
    world["db"].commit()
    return mapping


def _lot(world, output_id, batch, unit_cost, qty=100, name=GIN, unit="bottles"):
    db = world["db"]
    item = InventoryRepository(db).create_inventory_item(
        org_id=world["org"].id,
        name=name,
        quantity=str(qty),
        unit=unit,
        inventory_type=InventoryType.FINAL_PRODUCT.value,
        supplier_batch_number=batch,
        source_output_id=output_id,
    )
    price(db, world["org"].id, item.id, D(str(unit_cost)) * qty, qty)
    db.commit()
    return item


def _same_named_other(world):
    """A second workflow that also makes a "Wildflower" — another product with the same name."""
    other = declare_output(world["db"], world["org"].id, GIN, workflow="Barrel room")
    world["db"].commit()
    _map(world, other, "Barrel Wildflower 700ml")
    return other


def test_two_same_named_outputs_show_different_margins(world):
    other = _same_named_other(world)
    world["lot"]("A1", unit_cost="4")
    _lot(world, other, "B1", unit_cost="9")
    world["sell"]([("Wildflower Gin 700ml", 10, "400", "0"), ("Barrel Wildflower 700ml", 10, "400", "0")])

    rows = _report(world)["rows"]

    by_output = {row["source_output_id"]: row for row in rows}
    assert set(by_output) == {str(world["gin"]), str(other)}, rows
    # Each product costs at its own average (no lot was matched, so all 10 units are estimated).
    assert D(by_output[str(world["gin"])]["cost"]) == D("40")
    assert D(by_output[str(other)]["cost"]) == D("90")
    assert D(by_output[str(world["gin"])]["margin"]) == D("360")
    assert D(by_output[str(other)]["margin"]) == D("310")
    labels = {row["product"] for row in rows}
    assert len(labels) == 2, "colliding names are told apart"
    assert f"Barrel room – {GIN}" in labels
    assert not any(UUID_RE.search(label) for label in labels), labels


def test_a_rename_keeps_the_products_history_together(world, db):
    world["lot"]("A1", unit_cost="4")
    world["sell"]([("Wildflower Gin 700ml", 5, "200", "0")])  # October
    # Rename the workflow output and its mapping; the lots keep the old name.
    step = db.query(Step).filter(Step.org_id == world["org"].id).one()
    step.outputs = [{**output, "name": "Meadow Gin"} for output in step.outputs]
    mapping = db.query(ProductMapping).filter(ProductMapping.org_id == world["org"].id).one()
    mapping.biz_e_product_name = "Meadow Gin"
    db.commit()
    from datetime import date

    world["sell"]([("Wildflower Gin 700ml", 3, "120", "0")], day=date(2026, 11, 3))  # November

    rows = _report(world, "2026-10", "2026-11")["rows"]

    assert {row["source_output_id"] for row in rows} == {str(world["gin"])}
    assert {row["product"] for row in rows} == {"Meadow Gin"}, "both months show under the current name"
    assert sorted(row["month"] for row in rows) == ["2026-10", "2026-11"]
    # The renamed product still costs from its (old-named) lots: by identity, not by name.
    assert all(row["cost_status"] == "estimated" and row["cost"] is not None for row in rows), rows


def test_library_stock_folds_into_its_bottle(world):
    gin = world["gin"]
    library = library_output_id(gin)
    _lot(world, library, "LIB-1", unit_cost="6", name="Leftover", unit="bottles")
    _map(world, library, "Wildflower by the glass", name=f"{GIN} - Library stock")
    world["sell"]([("Wildflower by the glass", 2, "50", "0")])

    rows = _report(world)["rows"]

    assert len(rows) == 1, rows
    row = rows[0]
    assert row["source_output_id"] == str(library)
    # Its average comes from the bottle product's pool, which holds the library lot by its derived id.
    assert row["cost_status"] == "estimated"
    assert D(row["cost"]) == D("12")
    assert not row["needs_output"]


def test_unlinked_mappings_are_their_own_labelled_row_never_blended_by_name(world, db):
    world["lot"]("A1", unit_cost="4")
    # Old stock and an old mapping, both named "Wildflower", with no workflow output.
    unlinked_lot = InventoryRepository(db).create_inventory_item(
        org_id=world["org"].id,
        name=GIN,
        quantity="100",
        unit="bottles",
        inventory_type=InventoryType.FINAL_PRODUCT.value,
        supplier_batch_number="OLD",
    )
    price(db, world["org"].id, unlinked_lot.id, D("2000"), D("100"))  # 20 each: would skew any blend
    db.commit()
    unlinked = _map(world, None, "Wildflower legacy SKU")
    world["sell"]([("Wildflower Gin 700ml", 10, "400", "0"), ("Wildflower legacy SKU", 4, "160", "0")])

    rows = _report(world)["rows"]

    assert len(rows) == 2, rows
    linked = next(row for row in rows if row["source_output_id"] == str(world["gin"]))
    loose = next(row for row in rows if row["needs_output"])
    assert D(linked["cost"]) == D("40"), "the unlinked lot is not in the product's average"
    assert D(linked["units"]) == D("10") and D(linked["revenue"]) == D("400")
    assert loose["source_output_id"] is None
    assert loose["product_mapping_id"] == str(unlinked.id)
    assert "needs its workflow output" in loose["product"]
    assert D(loose["units"]) == D("4") and D(loose["revenue"]) == D("160")
    assert loose["cost"] is None and loose["cost_status"] == "unknown", "no average is borrowed by name"
    assert not UUID_RE.search(loose["product"])


def test_two_unlinked_mappings_with_one_name_stay_apart_and_say_which_is_which(world):
    first = _map(world, None, "Old SKU A", name="Rosé")
    second = _map(world, None, "Old SKU B", name="Rosé")
    world["sell"]([("Old SKU A", 1, "40", "0"), ("Old SKU B", 2, "80", "0")])

    rows = [row for row in _report(world)["rows"] if row["needs_output"]]

    assert {row["product_mapping_id"] for row in rows} == {str(first.id), str(second.id)}
    labels = {row["product"] for row in rows}
    assert len(labels) == 2, labels
    assert any("Old SKU A" in label for label in labels) and any("Old SKU B" in label for label in labels)


def test_a_credit_note_reverses_against_its_own_product_not_a_same_named_one(world, db):
    from datetime import date

    from app.features.crm.models.xero_credit_note import XeroCreditNote
    from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine

    other = _same_named_other(world)
    world["lot"]("A1", unit_cost="4")
    _lot(world, other, "B1", unit_cost="9")
    world["sell"]([("Wildflower Gin 700ml", 10, "400", "0"), ("Barrel Wildflower 700ml", 10, "400", "0")])
    other_mapping = (
        db.query(ProductMapping)
        .filter(ProductMapping.org_id == world["org"].id, ProductMapping.biz_e_source_output_id == other)
        .one()
    )
    note = XeroCreditNote(
        org_id=world["org"].id,
        xero_credit_note_id=f"cn-{uuid4()}",
        xero_tenant_id="t",
        number="CN-1",
        status="AUTHORISED",
        date=date(2026, 10, 20),
        currency="NZD",
        total=D("40"),
    )
    db.add(note)
    db.flush()
    db.add(
        XeroCreditNoteLine(
            org_id=world["org"].id,
            credit_note_id=note.id,
            line_key="c1",
            product_mapping_id=other_mapping.id,
            quantity=D("1"),
            line_amount=D("40"),
            is_current=True,
        )
    )
    db.commit()

    by_output = {row["source_output_id"]: row for row in _report(world)["rows"]}

    assert D(by_output[str(other)]["units"]) == D("9")
    assert D(by_output[str(other)]["revenue"]) == D("360")
    assert D(by_output[str(world["gin"])]["units"]) == D("10"), "the same-named product is untouched"


# --- Sales totals (crm_service) -------------------------------------------------------------------


def _service(db, mappings, rows):
    from app.features.crm.services.crm_service import CRMService

    service = CRMService.__new__(CRMService)
    service.db = db
    service.traceability_repo = SimpleNamespace(get_for_org=lambda _org_id: None)
    service.mapping_repo = SimpleNamespace(list_for_org=lambda _org_id: mappings)
    service.invoice_repo = SimpleNamespace(
        top_products=lambda *_a, **_k: rows,
        customer_product_breakdown=lambda *_a, **_k: rows,
        revenue_basis=lambda *_a, **_k: {},
    )
    return service


def _mapping(output_id, pattern, name=GIN):
    return SimpleNamespace(
        id=uuid4(),
        biz_e_product_name=name,
        biz_e_source_output_id=output_id,
        xero_description_pattern=pattern,
        match_type="exact",
        units_per_line=1,
    )


def _sales_rows():
    return [
        {
            "item_code": code,
            "description": description,
            "total_qty": qty,
            "total_revenue": revenue,
            "contact_id": "c1",
            "contact_name": "Bottle shop",
        }
        for code, description, qty, revenue in (
            ("A", "Wildflower Gin 700ml", 3, 120),
            ("A2", "Wildflower Gin single", 1, 40),
            ("B", "Barrel Wildflower 700ml", 5, 250),
        )
    ]


def test_sales_rankings_total_each_output_apart_and_merge_mappings_of_one_output(world, db):
    other = _same_named_other(world)
    mappings = [
        _mapping(world["gin"], "Wildflower Gin 700ml"),
        _mapping(world["gin"], "Wildflower Gin single"),
        _mapping(other, "Barrel Wildflower 700ml"),
    ]
    service = _service(db, mappings, _sales_rows())

    products = service.rankings(world["org"].id, entity="products", direction="top", limit=10)

    by_output = {product["source_output_id"]: product for product in products}
    assert by_output[str(world["gin"])]["total_qty"] == 4.0
    assert by_output[str(world["gin"])]["total_revenue"] == 160.0
    assert by_output[str(other)]["total_qty"] == 5.0
    assert by_output[str(world["gin"])]["description"] != by_output[str(other)]["description"]
    assert by_output[str(other)]["description"] == f"Barrel room – {GIN}"
    assert not any(UUID_RE.search(product["description"]) for product in products)


def test_products_by_store_total_each_output_apart(world, db):
    other = _same_named_other(world)
    mappings = [
        _mapping(world["gin"], "Wildflower Gin 700ml"),
        _mapping(world["gin"], "Wildflower Gin single"),
        _mapping(other, "Barrel Wildflower 700ml"),
    ]
    from datetime import date

    data = _service(db, mappings, _sales_rows()).product_sales_by_store(
        world["org"].id, date(2026, 1, 1), date(2026, 12, 31)
    )

    by_output = {product["source_output_id"]: product for product in data["products"]}
    assert by_output[str(world["gin"])]["total_units"] == 4.0
    assert by_output[str(other)]["total_units"] == 5.0
    store = data["customers"][0]
    assert len(store["products"]) == 2
    names = {product["product_name"] for product in data["products"]}
    assert len(names) == 2 and not any(UUID_RE.search(name) for name in names)


def test_a_mapping_with_no_output_totals_on_its_own_in_sales(world, db):
    mappings = [_mapping(world["gin"], "Wildflower Gin 700ml"), _mapping(None, "Wildflower Gin single")]
    rows = _sales_rows()[:2]

    products = _service(db, mappings, rows).rankings(world["org"].id, entity="products", direction="top", limit=10)

    assert len(products) == 2
    loose = next(product for product in products if product["needs_output"])
    assert loose["total_qty"] == 1.0 and "needs its workflow output" in loose["description"]


def test_a_cached_top_product_shows_the_outputs_current_name(world, db):
    """The Sales overview caches top products by output id and labels them live."""
    from app.core.services.product_identity import label_outputs

    cached = [{"description": GIN, "source_output_id": str(world["gin"]), "needs_output": False}]
    step = db.query(Step).filter(Step.org_id == world["org"].id).one()
    step.outputs = [{**output, "name": "Meadow Gin"} for output in step.outputs]
    db.commit()

    assert label_outputs(db, world["org"].id, cached, "description")[0]["description"] == "Meadow Gin"


def test_live_labels_stay_distinct_from_unlinked_mapping_labels(world, db):
    from app.core.services.product_identity import label_outputs

    step = db.query(Step).filter(Step.org_id == world["org"].id).one()
    label = "Gin – needs its workflow output"
    step.outputs = [{**output, "name": label} for output in step.outputs]
    db.commit()
    rows = [
        {"description": GIN, "source_output_id": str(world["gin"])},
        {"description": label, "source_output_id": None, "needs_output": True},
        {"description": f"{label} (2)", "source_output_id": None, "needs_output": True},
    ]

    result = label_outputs(db, world["org"].id, rows, "description")

    assert result[0]["description"] == label
    assert len({row["description"].casefold() for row in result}) == 3
    assert rows[0]["description"] == GIN


def test_customer_rankings_combine_aliases_before_applying_limit(world, db):
    other = _same_named_other(world)
    mappings = [
        _mapping(world["gin"], "Wildflower Gin 700ml"),
        _mapping(world["gin"], "Wildflower Gin single"),
        _mapping(other, "Barrel Wildflower 700ml"),
    ]
    sales = _sales_rows()
    sales[0]["total_revenue"], sales[1]["total_revenue"] = 150, 140
    service = _service(db, mappings, sales)
    service.invoice_repo.monthly_sales_totals_for_contact = lambda **_: []
    service.invoice_repo.top_products_for_contact = lambda **_: sales

    pairs = service.rankings(world["org"].id, entity="customers_by_product", direction="top", limit=1)
    assert [(row.get("source_output_id"), row["total_revenue"]) for row in pairs] == [(str(world["gin"]), 290)]
    customer = service.get_customer_analytics(uuid4(), world["org"].id)
    assert [(row["source_output_id"], row["total_qty"]) for row in customer["top_products"]] == [
        (str(world["gin"]), 4),
        (str(other), 5),
    ]


def test_mapped_nonfinal_output_is_relabelled_even_without_stock(world, db):
    from app.core.services.product_identity import label_outputs

    step = db.query(Step).filter(Step.org_id == world["org"].id).one()
    step.outputs = [{**output, "name": "Renamed spirit"} for output in step.outputs]
    db.add(Step(org_id=step.org_id, process_id=step.process_id, name="Pack", step_number=2, position=2000, outputs=[]))
    db.commit()
    rows = [{"description": GIN, "source_output_id": str(world["gin"])}]

    assert label_outputs(db, world["org"].id, rows, "description")[0]["description"] == "Renamed spirit"


def test_numberless_margin_documents_show_readable_references(world, db):
    from app.features.crm.models.xero_credit_note import XeroCreditNote

    invoice = world["sell"]([("Wildflower Gin 700ml", 3, "120", "0")])
    credit = margins_tests._credit(world, db)
    invoice.invoice_number = None
    note = db.get(XeroCreditNote, credit.credit_note_id)
    note.number = None
    db.commit()

    references = {line["reference"] for row in _report(world)["rows"] for line in row["lines"]}
    assert references == {"Unnumbered invoice", "Unnumbered credit note"}
