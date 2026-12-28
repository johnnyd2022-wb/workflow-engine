"""NAMEID-EXCISE: a Customs product profile is its workflow output, never its name.

Spec .agents/specs/nameid-excise.md. Two workflows here each make a "Gin" with its own ABV and
pack size. Excise, sales excise, the LAL reconciliation, costing's litres split, tastings and
opening stock must each use the profile of the output the stock (or sale) was made from. A
profile nobody has linked to an output matches nothing, however its name reads, and asks for a
"Workflow – Output" pick.
"""

import re
from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError

from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.inventory_movement import InventoryMovement, InventoryMovementType
from app.core.db.models.organisation import Organisation
from app.core.db.models.step import Step
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.domain.inventory_quantity_guard import InventoryQuantityWriteReason, allow_inventory_quantity_write
from app.core.domain.library_stock import library_output_id
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.excise import ExciseLodgement, ExciseRate
from app.features.compliant.modules.nz_alcohol import excise, sales_excise
from app.features.compliant.service import ComplianceService
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from tests.dag_traversal_helpers import clear_org_synthetic_data
from tests.product_outputs import declare_output
from tests.test_compliant_routes import _admin_client, flask_app  # noqa: F401 -- fixture re-export

GIN = "Gin"
SEPT = date(2026, 9, 1)
PRODUCTS_API = "/api/compliant/nz-alcohol/excise/products"
UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


def _purge(db, org_id):
    db.rollback()
    for model in (
        ExciseLodgement,
        ExciseRate,
        AlcoholProductProfile,
        SalesFifoAllocation,
        XeroInvoiceLineItem,
        XeroInvoice,
        ProductMapping,
        InventoryMovement,
    ):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    db.commit()
    clear_org_synthetic_data(db, org_id)
    db.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def world(db, flask_app):  # noqa: F811
    """Harbour's Gin (40%, 700 mL, tariff A) and Island's Gin (47%, 500 mL, tariff B): one name."""
    org, client = _admin_client(db, flask_app)
    client.put("/api/compliant/profile", json={"enabled": True, "settings": {"alcohol_product_types": ["spirits"]}})
    harbour = declare_output(db, org.id, GIN, workflow="Harbour")
    island = declare_output(db, org.id, GIN, workflow="Island")
    profiles = {}
    for output, label, abv, ml, tariff in (
        (harbour, GIN, "40", "700", "TEST-HARBOUR"),
        (island, f"Island – {GIN}", "47", "500", "TEST-ISLAND"),
    ):
        profiles[output] = AlcoholProductProfile(
            org_id=org.id,
            inventory_name=label,
            output_id=output,
            product_type="spirits",
            abv_percent=Decimal(abv),
            pack_volume_ml=Decimal(ml),
            customs_product_code=tariff,
        )
        db.add(profiles[output])
        db.add(ExciseRate(org_id=org.id, tariff_item=tariff, rate_per_lal=Decimal("10"), effective_from=SEPT))
    db.commit()
    repo = InventoryRepository(db)

    def lot(output, qty=100, *, name=GIN, unit="bottles", batch=None):
        # No ABV on the lot or a batch: the profile's fallback is the strength, so it shows.
        return repo.create_inventory_item(
            org_id=org.id,
            name=name,
            quantity=str(qty),
            unit=unit,
            inventory_type=InventoryType.FINAL_PRODUCT.value,
            supplier_batch_number=batch or f"B-{uuid4().hex[:4]}",
            source_output_id=output,
        )

    def sell(item, qty, day=date(2026, 9, 10)):
        invoice = XeroInvoice(
            org_id=org.id,
            xero_invoice_id=f"inv-{uuid4()}",
            xero_tenant_id="t",
            invoice_type="ACCREC",
            status="AUTHORISED",
            invoice_number=f"INV-{uuid4().hex[:4]}",
            date=day,
        )
        db.add(invoice)
        db.flush()
        db.add(
            SalesFifoAllocation(
                org_id=org.id,
                xero_invoice_id=invoice.xero_invoice_id,
                xero_line_key="l1",
                inventory_item_id=item.id,
                product_name=item.name,
                quantity=Decimal(str(qty)),
                unit=item.unit,
            )
        )
        db.commit()

    yield {
        "org": org,
        "client": client,
        "db": db,
        "harbour": harbour,
        "island": island,
        "profiles": profiles,
        "lot": lot,
        "sell": sell,
    }
    _purge(db, org.id)


def _draft(world):
    return excise.draft(world["db"], world["org"].id, SEPT, "monthly", today=date(2026, 10, 5))


def _by_product(lines):
    return {line["product"]: line for line in lines}


# --- the excise return ------------------------------------------------------------------------


def test_excise_return_uses_each_outputs_own_profile_when_names_collide(world):
    harbour_lot, island_lot = world["lot"](world["harbour"]), world["lot"](world["island"])
    world["sell"](harbour_lot, 10)
    world["sell"](island_lot, 10)

    lines = _by_product(_draft(world)["lines"])

    # Two lines, labelled by workflow: one name never merges two products.
    assert set(lines) == {f"Harbour – {GIN}", f"Island – {GIN}"}
    harbour, island = lines[f"Harbour – {GIN}"], lines[f"Island – {GIN}"]
    # 10 x 0.7 L x 40% = 2.8 LAL under Harbour's tariff; 10 x 0.5 L x 47% = 2.35 under Island's.
    assert (harbour["tariff_item"], harbour["litres"], harbour["lal"]) == ("TEST-HARBOUR", "7", "2.8")
    assert (island["tariff_item"], island["litres"], island["lal"]) == ("TEST-ISLAND", "5", "2.35")
    assert [r["item_id"] for r in harbour["removals"]] == [str(harbour_lot.id)]
    assert [r["item_id"] for r in island["removals"]] == [str(island_lot.id)]
    assert {line["description"] for line in _draft(world)["entry"]["lines"]} == set(lines)


def test_renaming_the_output_and_its_lots_keeps_the_profile_and_the_return(world):
    db, org = world["db"], world["org"]
    lot = world["lot"](world["harbour"])
    world["sell"](lot, 10)
    # A rename in the designer keeps the output's id; the lots are renamed too.
    step = db.query(Step).filter(Step.org_id == org.id, Step.outputs.contains([{"id": str(world["harbour"])}])).one()
    step.outputs = [{**step.outputs[0], "name": "Harbour Reserve"}]
    db.query(InventoryItem).filter(InventoryItem.id == lot.id).update({InventoryItem.name: "Harbour Reserve"})
    db.commit()

    draft = _draft(world)

    (line,) = draft["lines"]
    assert line["product"] == "Harbour Reserve" and line["lal"] == "2.8" and line["tariff_item"] == "TEST-HARBOUR"
    assert draft["problems"] == []


def test_an_unlinked_profile_is_never_matched_by_name_and_asks_for_a_pick(world):
    db, org, client = world["db"], world["org"], world["client"]
    rum = declare_output(db, org.id, "Rum", workflow="Rum still")
    db.add(
        AlcoholProductProfile(
            org_id=org.id, inventory_name="Rum", product_type="spirits", pack_volume_ml=Decimal("700"), abv_percent=40
        )
    )
    db.commit()
    world["sell"](world["lot"](rum, name="Rum"), 3)

    draft = _draft(world)

    # Same name, but the profile names no output: the rum is listed as not set up, never guessed.
    assert [line["product"] for line in draft["lines"]] == []
    (problem,) = draft["problems"]
    assert (problem["product"], problem["reason"], problem["removals"]) == ("Rum", "Not set up as an excise product", 1)
    assert problem["output_id"] == str(rum) and problem["profile_id"] is None
    # Customs settings asks for its "Workflow – Output", offering only outputs with no profile.
    rows = client.get(PRODUCTS_API).get_json()["products"]
    (legacy,) = [row for row in rows if row["needs_output"]]
    assert legacy["name"] == "Rum" and legacy["output_id"] is None
    assert [w["label"] for w in legacy["workflows"]] == ["Rum"]
    assert all(not UUID_TEXT.search(row["name"]) for row in rows)
    assert "Rum" in excise.position(db, org.id, None, today=date(2026, 10, 5))["setup"]["incomplete"]

    # Picked by id, the same profile now describes the rum.
    saved = client.put(
        PRODUCTS_API,
        json={"profile_id": legacy["profile_id"], "output_id": str(rum), "pack_volume_ml": "700", "abv_fallback": "40"},
    )
    assert saved.status_code == 200, saved.get_json()
    (line,) = _draft(world)["lines"]
    assert line["product"] == "Rum" and line["lal"] == "0.84"  # 3 x 0.7 L x 40%


def test_library_stock_shares_its_bottles_profile(world):
    db, org = world["db"], world["org"]
    library = world["lot"](library_output_id(world["island"]), 1500, name=f"{GIN} - Library stock", unit="ml")
    other = declare_output(db, org.id, "Plum gin", workflow="Plum")  # an output with no Customs profile
    stranger = world["lot"](library_output_id(other), 1500, name=f"{GIN} - Library stock", unit="ml")

    shared, unknown = excise.measure(db, org.id, [(library, "1500"), (stranger, "1500")], SEPT)

    # 1.5 L at Island's 47% under Island's tariff ($10/LAL); the stranger's output has no profile.
    assert (shared["litres"], shared["abv_percent"], shared["lal"], shared["duty"]) == ("1.5", "47", "0.705", "7.05")
    assert unknown["duty"] is None and unknown["abv_percent"] is None
    result = excise.compute_lines(
        db, org.id, [excise.Removal("moved_out", SEPT, None, stranger, Decimal(1500), "Transfer")], SEPT
    )
    assert result["problems"][0]["output_id"] == str(other)


@pytest.mark.parametrize("library_first", [True, False])
def test_return_reports_mixed_bottles_and_library_stock_in_litres(world, library_first):
    bottles = world["lot"](world["harbour"])
    library = world["lot"](library_output_id(world["harbour"]), 1500, unit="ml", name=f"{GIN} - Library stock")
    removals = [
        excise.Removal("sale", SEPT, None, bottles, Decimal("10"), "INV-B"),
        excise.Removal("moved_out", SEPT, None, library, Decimal("1500"), "Transfer"),
    ]
    result = excise.compute_lines(world["db"], world["org"].id, removals[::-1] if library_first else removals, SEPT)
    (line,) = result["entry"]["lines"]
    assert (line["units"], line["unit"], line["supplementary_litres"], line["statistical_lal"], line["duty"]) == (
        "8.5",
        "L",
        "8.500",
        "3.400",
        "34.00",
    )


# --- sales excise and the LAL reconciliation -----------------------------------------------------


def test_sales_excise_uses_each_mappings_own_profile_when_names_collide(world):
    db, org = world["db"], world["org"]
    for output, pattern in ((world["harbour"], "Harbour Gin"), (world["island"], "Island Gin")):
        db.add(
            ProductMapping(
                org_id=org.id, biz_e_product_name=GIN, biz_e_source_output_id=output, xero_description_pattern=pattern
            )
        )
    invoice = XeroInvoice(
        org_id=org.id,
        xero_invoice_id=f"inv-{uuid4()}",
        xero_tenant_id="t",
        invoice_type="ACCREC",
        status="AUTHORISED",
        invoice_number="INV-1",
        date=date(2026, 9, 14),
    )
    db.add(invoice)
    db.flush()
    for key, (description, qty) in enumerate((("Harbour Gin", 10), ("Island Gin", 10))):
        db.add(
            XeroInvoiceLineItem(
                org_id=org.id,
                invoice_id=invoice.id,
                xero_line_item_id=f"l{key}",
                description=description,
                quantity=Decimal(qty),
            )
        )
    db.commit()

    rows = {row["product"]: row for row in sales_excise.month_report(db, org.id, SEPT, today=date(2026, 10, 5))["rows"]}

    assert set(rows) == {f"Harbour – {GIN}", f"Island – {GIN}"}
    harbour, island = rows[f"Harbour – {GIN}"], rows[f"Island – {GIN}"]
    assert (harbour["supplementary_litres"], harbour["abv_percent"], harbour["tariff_item"]) == (
        "7",
        "40",
        "TEST-HARBOUR",
    )
    assert (island["supplementary_litres"], island["abv_percent"], island["tariff_item"]) == ("5", "47", "TEST-ISLAND")


def test_sales_excise_uses_the_physical_allocation_after_a_mapping_changes(world):
    db, org = world["db"], world["org"]
    harbour = world["lot"](world["harbour"])
    world["sell"](harbour, 10)
    invoice = db.query(XeroInvoice).filter_by(org_id=org.id).one()
    db.add_all(
        [
            XeroInvoiceLineItem(
                org_id=org.id, invoice_id=invoice.id, xero_line_item_id="l1", description="Gin", quantity=12
            ),
            ProductMapping(
                org_id=org.id,
                biz_e_product_name=GIN,
                biz_e_source_output_id=world["island"],
                xero_description_pattern="Gin",
            ),
        ]
    )
    db.commit()

    report = sales_excise.month_report(db, org.id, SEPT, today=date(2026, 10, 5))
    rows = {row["product"]: row for row in report["rows"]}
    assert rows[f"Harbour – {GIN}"]["lal"] == "2.8"
    assert rows[f"Harbour – {GIN}"]["tariff_item"] == "TEST-HARBOUR"
    assert rows[f"Island – {GIN}"]["lal"] == "0.47"
    assert rows[f"Island – {GIN}"]["tariff_item"] == "TEST-ISLAND"


def test_stocktake_ties_lodged_lal_to_renamed_outputs_and_keeps_unidentified_history(world):
    from app.core.db.models.stocktake import Stocktake
    from app.features.inventory import stocktake

    db, org = world["db"], world["org"]
    harbour = world["lot"](world["harbour"])
    island = world["lot"](world["island"])
    computed = excise.compute_lines(
        db,
        org.id,
        [excise.Removal("sale", SEPT, None, lot, Decimal("10"), "INV-1") for lot in (harbour, island)],
        SEPT,
    )
    # Pre-identity snapshots may have either a lot id or only a label.
    computed["lines"].append({"product": "Former Gin", "lal": "1.5", "removals": [{"item_id": str(harbour.id)}]})
    computed["lines"].append({"product": GIN, "lal": "0.25"})
    db.add(
        ExciseLodgement(
            org_id=org.id,
            period_start=SEPT,
            period_end=date(2026, 9, 30),
            lodged_on=date(2026, 10, 3),
            snapshot=computed,
        )
    )
    step = db.query(Step).filter(Step.org_id == org.id, Step.outputs.contains([{"id": str(world["harbour"])}])).one()
    step.outputs = [{**step.outputs[0], "name": "Coastal Gin"}]
    count = stocktake.start_stocktake(db, org.id, date(2026, 10, 5), "scheduled", None, None)
    db.commit()
    try:
        rows = {row["product"]: row for row in stocktake.reconcile(db, org.id, count)["products"]}
        assert set(rows) == {"Coastal Gin", GIN}
        assert rows["Coastal Gin"]["declared"] == "4.3"
        # The legacy labels collide with the Island product but their measures stay separate.
        records = stocktake.reconcile(db, org.id, count)["products"]
        assert [(row["declared"], row.get("declared_only", False)) for row in records if row["product"] == GIN] == [
            ("2.35", False),
            ("0.25", True),
        ]
    finally:
        db.rollback()
        db.query(Stocktake).filter_by(id=count.id).delete()
        db.commit()


def test_lal_reconciliation_uses_each_lots_own_profile(world):
    db, org = world["db"], world["org"]
    harbour, island = world["lot"](world["harbour"], 10, unit="L"), world["lot"](world["island"], 10, unit="L")
    nameless = world["lot"](None, 10, unit="L")  # same name, no output: never matched by its name
    library = world["lot"](library_output_id(world["island"]), 10, unit="L", name=f"{GIN} - Library stock")
    with allow_inventory_quantity_write(InventoryQuantityWriteReason.REPOSITORY_CREATE):
        for item in (harbour, island, nameless, library):
            db.add(
                InventoryMovement(
                    id=uuid4(),
                    org_id=org.id,
                    inventory_item_id=item.id,
                    movement_type=InventoryMovementType.PRODUCTION.value,
                    quantity=Decimal("10"),
                    unit="L",
                )
            )
        db.commit()

    result = ComplianceService(db).customs_reconciliation(org.id)

    assert result["production_litres_of_alcohol"] == "13.4000"  # 10 L x 40% + 20 L x 47%
    assert result["profiled_product_count"] == 2
    assert result["unprofiled_movement_count"] == 1 and result["unprofiled_inventory_names"] == [GIN]


# --- costing, tastings, opening stock ------------------------------------------------------------


def test_litres_split_reads_each_lots_own_profile(db, flask_app):  # noqa: F811
    from app.features.costing import service
    from tests.costing_helpers import D, complete, execution_cost, lot, new_org, price, purge, user_client, workflow

    org = new_org(db)
    client = user_client(db, flask_app, org)
    try:
        spirit = lot(db, org.id, "Neutral spirit", 10, "L")
        price(db, org.id, spirit.id, 90, 10)
        execution, (step,) = workflow(db, org.id, [[{"name": "Gin", "unit": "bottles"}]])
        output = step.step.outputs[0]["id"]
        complete(
            client,
            execution,
            step,
            [(spirit, 10, "L")],
            [{"name": "Gin", "quantity": 10, "unit": "bottles", "output_id": output, "library_remainder_ml": "2000"}],
        )
        # This batch's product is labelled differently from its lots; another product carries the
        # lots' name with a different pack size. A name lookup would take the wrong one.
        db.add(
            AlcoholProductProfile(
                org_id=org.id,
                inventory_name="Costing – Gin",
                output_id=UUID(output),
                product_type="spirits",
                pack_volume_ml=700,
            )
        )
        db.add(
            AlcoholProductProfile(
                org_id=org.id, inventory_name="Gin", output_id=uuid4(), product_type="spirits", pack_volume_ml=100
            )
        )
        db.commit()
        service.set_settings(db, org.id, split_basis="litres")

        result = execution_cost(db, org.id, execution.id)

        values = {row["name"]: D(row["known_amount"]) for row in result["outputs"]}
        # 10 x 700 mL = 7 L of bottles, 2 L of library stock: 70 / 20 of the 90.
        assert values["Gin"] == D("70.0000") and values["Gin - Library stock"] == D("20.0000")
        assert result["split_assumed"] is False
    finally:
        purge(db, org)


def test_opening_stock_is_excised_by_its_picked_outputs_profile(world):
    db, org, client = world["db"], world["org"], world["client"]
    assert client.put("/api/core/go-live", json={"go_live_date": "2026-08-01"}).status_code == 200
    created = client.post(
        "/api/core/opening-stock",
        json={
            "items": [
                {"name": GIN, "unit": "bottles", "quantity": "24", "source_output_id": str(world["island"])},
                {
                    "name": GIN,
                    "unit": "ml",
                    "quantity": "350",
                    "source_output_id": str(world["island"]),
                    "library": True,
                },
                {"name": GIN, "unit": "bottles", "quantity": "6"},  # no product picked: never matched by name
            ]
        },
    )
    assert created.status_code == 201, created.get_json()
    db.expire_all()
    lots = (
        db.query(InventoryItem)
        .filter(InventoryItem.org_id == org.id, InventoryItem.extra_data.contains({"opening_stock": True}))
        .order_by(InventoryItem.quantity.desc())
        .all()
    )
    bottles, library, unpicked = (next(i for i in lots if i.quantity == q) for q in (24, 350, 6))

    measured = excise.measure(db, org.id, [(bottles, "24"), (library, "350"), (unpicked, "6")], SEPT)

    assert (measured[0]["litres"], measured[0]["lal"]) == ("12", "5.64")  # 24 x 0.5 L at Island's 47%
    assert (measured[1]["litres"], measured[1]["lal"]) == ("0.35", "0.1645")  # its library stock: Island's too
    assert measured[2]["litres"] is None and measured[2]["lal"] is None


# --- Customs settings ---------------------------------------------------------------------------


def test_settings_rows_are_outputs_labelled_without_ids(world):
    rows = world["client"].get(PRODUCTS_API).get_json()["products"]

    by_output = {row["output_id"]: row for row in rows}
    assert by_output[str(world["harbour"])]["name"] == f"Harbour – {GIN}"
    assert by_output[str(world["island"])]["name"] == f"Island – {GIN}"
    assert by_output[str(world["harbour"])]["pack_volume_ml"] == "700"
    assert by_output[str(world["island"])]["pack_volume_ml"] == "500"
    assert not any(row["needs_output"] for row in rows)
    assert all(not UUID_TEXT.search(row["name"]) for row in rows)


def test_settings_refuses_a_second_profile_or_a_re_point(world):
    client, harbour = world["client"], world["profiles"][world["harbour"]]
    # Saving by output id updates that output's own profile; it never makes a second one.
    seen = {"pack_volume_ml": "700"}
    saved = client.put(PRODUCTS_API, json={"output_id": str(world["harbour"]), "pack_volume_ml": "750", "seen": seen})
    assert saved.status_code == 200 and saved.get_json()["saved_profile_id"] == str(harbour.id)
    assert world["db"].query(AlcoholProductProfile).filter_by(org_id=world["org"].id).count() == 2
    # A linked profile is its output: it can't be moved onto another product's stock.
    moved = client.put(PRODUCTS_API, json={"profile_id": str(harbour.id), "output_id": str(world["island"])})
    assert moved.status_code == 400
    # A name alone never finds or makes a profile.
    assert client.put(PRODUCTS_API, json={"name": GIN, "pack_volume_ml": "700"}).status_code == 400


def test_settings_can_classify_identified_stock_after_its_output_is_removed(world):
    db, org, client = world["db"], world["org"], world["client"]
    output = declare_output(db, org.id, "Retired Rum")
    lot = world["lot"](output, name="Retired Rum")
    world["sell"](lot, 2)
    step = db.query(Step).filter(Step.org_id == org.id, Step.outputs.contains([{"id": str(output)}])).one()
    step.outputs = []
    db.commit()

    (problem,) = _draft(world)["problems"]
    assert problem["output_id"] == str(output)
    rows = client.get(PRODUCTS_API).get_json()["products"]
    retired = next(row for row in rows if row["output_id"] == str(output))
    assert retired["name"] == "Retired Rum" and not retired["configured"]
    saved = client.put(
        PRODUCTS_API,
        json={"output_id": str(output), "pack_volume_ml": "700", "abv_fallback": "40", "tariff_item": "TEST-HARBOUR"},
    )
    assert saved.status_code == 200
    (line,) = _draft(world)["lines"]
    assert (line["product"], line["lal"]) == ("Retired Rum", "0.56")


def test_settings_preserves_uniqueness_after_truncating_long_labels(world):
    db, org, client = world["db"], world["org"], world["client"]
    name = "Very long gin " + "x" * 120
    outputs = [declare_output(db, org.id, name, workflow="Distillery " + "y" * 220) for _ in range(3)]
    db.commit()

    for output in outputs:
        assert client.put(PRODUCTS_API, json={"output_id": str(output), "pack_volume_ml": "700"}).status_code == 200
    rows = client.get(PRODUCTS_API).get_json()["products"]
    labels = {row["inventory_name"] for row in rows if row["output_id"] in {str(output) for output in outputs}}
    assert len(labels) == 3 and all(len(label) <= 255 for label in labels)


def test_settings_locks_the_legacy_profile_before_deciding_its_output(world):
    db, org, client = world["db"], world["org"], world["client"]
    output = declare_output(db, org.id, "Rum")
    profile = AlcoholProductProfile(org_id=org.id, inventory_name="Legacy Rum", product_type="spirits")
    db.add(profile)
    db.commit()
    profile_id = profile.id
    engine = db.get_bind()
    lock_states = []

    def observe_read(_conn, _cursor, statement, parameters, _context, _executemany):
        if (
            not statement.startswith("SELECT")
            or not isinstance(parameters, dict)
            or profile_id not in parameters.values()
        ):
            return
        with engine.connect() as contender:
            try:
                contender.execute(
                    text("SELECT id FROM compliance_alcohol_product_profiles WHERE id = :id FOR UPDATE NOWAIT"),
                    {"id": str(profile_id)},
                )
            except OperationalError as exc:
                assert exc.orig.pgcode == "55P03"
                lock_states.append(True)
            else:
                lock_states.append(False)

    event.listen(engine, "after_cursor_execute", observe_read)
    try:
        result = client.put(PRODUCTS_API, json={"profile_id": str(profile_id), "output_id": str(output)})
    finally:
        event.remove(engine, "after_cursor_execute", observe_read)
    assert result.status_code == 200
    assert lock_states and lock_states[0]


# --- legacy data ---------------------------------------------------------------------------------


def test_backfill_links_only_unambiguous_profiles_and_reverses_exactly(db, flask_app):  # noqa: F811
    from app.core.db.migrations.versions.nameid_excise_001 import backfill
    from app.core.db.models.process import Process

    org, _client = _admin_client(db, flask_app)
    try:
        vodka = declare_output(db, org.id, "Vodka", workflow="Vodka still")
        declare_output(db, org.id, "Gin", workflow="Harbour")
        declare_output(db, org.id, "Gin", workflow="Island")
        renamed = declare_output(db, org.id, "Aquavit 2027", workflow="Aquavit")
        cider = declare_output(db, org.id, "Cider", workflow="Orchard")
        aquavit_process = (
            db.query(Process.id)
            .join(Step, Step.process_id == Process.id)
            .filter(Step.org_id == org.id, Step.outputs.contains([{"id": str(renamed)}]))
            .scalar()
        )
        profiles = {
            name: AlcoholProductProfile(org_id=org.id, inventory_name=name, product_type="spirits", process_id=process)
            for name, process in (
                ("VODKA", None),  # one output of that name: linked
                ("Gin", None),  # two workflows make it: left for a pick
                ("Rum", None),  # nothing makes it: left alone
                ("Aquavit", aquavit_process),  # linked to its workflow by !790, whose only output was renamed
                ("Cider", None),  # two profiles claim one output (case-insensitive): neither gets it
                ("CIDER ", None),
            )
        }
        db.add_all(profiles.values())
        db.commit()

        changes = backfill(db.connection(), org.id)
        db.commit()
        for profile in profiles.values():
            db.refresh(profile)

        assert profiles["VODKA"].output_id == vodka and profiles["VODKA"].process_id is not None
        assert profiles["Aquavit"].output_id == renamed and profiles["Aquavit"].process_id == aquavit_process
        for name in ("Gin", "Rum", "Cider", "CIDER "):
            assert profiles[name].output_id is None, name
        assert cider  # declared, and still nobody's
        # Every change carries the old values the downgrade puts back.
        assert {pid: (old_process, old_output) for pid, (old_process, old_output, _, _) in changes.items()} == {
            profiles["VODKA"].id: (None, None),
            profiles["Aquavit"].id: (aquavit_process, None),
        }
        # Re-running changes nothing: linked profiles are left as they are.
        assert backfill(db.connection(), org.id) == {}
    finally:
        db.rollback()
        db.query(AlcoholProductProfile).filter(AlcoholProductProfile.org_id == org.id).delete()
        db.commit()
        _purge(db, org.id)


def test_backfill_does_not_assign_a_disputed_or_replacement_output(world):
    from app.core.db.migrations.versions.nameid_excise_001 import backfill

    db, org = world["db"], world["org"]
    disputed = declare_output(db, org.id, "Vodka")
    replacement = declare_output(db, org.id, "Replacement Rum", workflow="Rum")
    historical = declare_output(db, org.id, "Retired Rum", workflow="Former rum")
    world["lot"](historical, name="Retired Rum")
    retired_step = db.query(Step).filter(Step.org_id == org.id, Step.outputs.contains([{"id": str(historical)}])).one()
    retired_step.outputs = []
    process_id = (
        db.query(Step.process_id)
        .filter(Step.org_id == org.id, Step.outputs.contains([{"id": str(replacement)}]))
        .scalar()
    )
    missing_id = declare_output(db, org.id, "Brandy")
    declare_output(db, org.id, "Brandy", workflow="Second brandy")
    step = db.query(Step).filter(Step.org_id == org.id, Step.outputs.contains([{"id": str(missing_id)}])).one()
    step.outputs = [{"name": "Brandy", "quantity": 1, "unit": "bottles"}]
    db.commit()

    with db.begin_nested() as savepoint:
        db.execute(text("DROP INDEX uq_compliance_alcohol_product_org_output"))
        profiles = [
            AlcoholProductProfile(
                org_id=org.id, inventory_name=name, product_type="spirits", output_id=output, process_id=process
            )
            for name, output, process in (
                ("Old vodka setup", disputed, None),
                ("Other vodka setup", disputed, None),
                ("Vodka", None, None),
                ("Retired Rum", None, process_id),
                ("Brandy", None, None),
            )
        ]
        db.add_all(profiles)
        db.flush()
        changes = backfill(db.connection(), org.id)
        for profile in profiles:
            db.refresh(profile)
        assert [profile.output_id for profile in profiles] == [None] * 5
        assert set(changes) == {profile.id for profile in profiles[:2]}
        savepoint.rollback()


# --- tenant isolation ----------------------------------------------------------------------------


def test_another_orgs_profile_for_the_same_output_id_is_never_used(world, db, flask_app):  # noqa: F811
    other, _client = _admin_client(db, flask_app)
    try:
        lonely = declare_output(db, world["org"].id, "Pear brandy", workflow="Pear")
        # Another business's profile pointing at this org's output id (forged): never consulted.
        db.add(
            AlcoholProductProfile(
                org_id=other.id,
                inventory_name="Pear brandy",
                output_id=lonely,
                product_type="spirits",
                pack_volume_ml=Decimal("700"),
                abv_percent=Decimal("40"),
                customs_product_code="TEST-HARBOUR",
            )
        )
        db.commit()
        world["sell"](world["lot"](lonely, name="Pear brandy"), 2)

        draft = _draft(world)

        assert draft["lines"] == []
        assert [p["reason"] for p in draft["problems"]] == ["Not set up as an excise product"]
        refused = world["client"].put(PRODUCTS_API, json={"output_id": str(uuid4())})
        assert refused.status_code == 400
    finally:
        _purge(db, other.id)
