"""The worked example from WB STOCK-ON-HAND-RULES: ten facts about one gin, read by every rule.

The strict figures are what the rules say. The planning, Hub and list figures are what those pages
showed before they shared one module, so this also proves that moving them changed no number.
"""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.feature_subscription import FeatureSubscription
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.organisation import Organisation
from app.core.db.models.site import Site
from app.core.db.models.stock_location import StockLocation
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.services import stock_availability as rules
from app.core.services.lot_holds import place_hold
from app.features.hub import core_bridge
from app.features.planning import stock
from app.features.planning.forecast_models import PlanningMaterialCommitment
from app.features.planning.models import PlanningLotLink
from tests.features.planning import test_capacity_start_replan as planned
from tests.features.planning import test_demand_sources as sources

flask_app = sources.flask_app
base_demand_world = sources.base_demand_world
demand_world = sources.demand_world

TODAY = date.today()


@pytest.fixture
def gin(db, demand_world, monkeypatch):
    org_id, _, batches = planned._assessed(db, demand_world, monkeypatch)
    output_id = demand_world[2][org_id]
    db.add(FeatureSubscription(org_id=org_id, feature_key="multi_site"))
    db.get(Organisation, org_id).multiple_sites_enabled = True
    main = planned._site(db, org_id)
    shop = Site(org_id=org_id, name="Shop")
    breakage = StockLocation(org_id=org_id, site_id=main.id, name="Breakage", system_kind="stocktake_loss")
    db.add_all([shop, breakage])
    db.flush()

    def lot(quantity, *, site_id=None, **fields):
        item = sources._stock(db, org_id, output_id, quantity, site_id=site_id)
        for name, value in fields.items():
            setattr(item, name, value)
        db.flush()
        return item

    plain = lot(100)
    place_hold(db, org_id, lot(40).id, "Failed retest", None)
    lot(30, expiry_date=TODAY - timedelta(days=21))
    ready = datetime.now(UTC) + timedelta(days=14)
    lot(60, extra_data={"ready_date_actual": ready.isoformat()})
    lot(20, extra_data={"on_hold": True})
    # Written to the table: the app refuses to save a lot in this old form once its stock guard is on.
    old = lot(50)
    table = InventoryItem.__table__
    db.execute(
        table.update().where(table.c.id == old.id).values(extra_data={"contract_customer_id": "an-old-customer"})
    )
    db.expire(old)
    lot(10, location_id=breakage.id)
    lot(25, site_id=shop.id)
    lot(15, extra_data={"library_stock": True})

    step = db.query(ExecutionStep).filter_by(org_id=org_id, id=plain.source_execution_step_id).one()
    step.actual_inputs = [{"inventory_item_id": str(plain.id), "quantity": "12", "unit": "bottles"}]
    held = db.query(PlanningMaterialCommitment).filter_by(org_id=org_id, batch_id=batches[0].id).first()
    db.add(
        PlanningMaterialCommitment(
            org_id=org_id,
            batch_id=held.batch_id,
            assessment_id=held.assessment_id,
            inventory_item_id=plain.id,
            material="Gin",
            quantity=Decimal("18"),
            unit="bottles",
        )
    )
    db.flush()
    return org_id, output_id, ready, main


def _total(db, gin, rule, *filters, **kwargs):
    org_id, output_id, *_ = gin
    kwargs.setdefault("ready_by", datetime.now(UTC))
    lots, reasons = rules.lots(
        db, org_id, rule, InventoryItem.source_output_id == output_id, *filters, unit="bottles", as_of=TODAY, **kwargs
    )
    assert reasons == []
    return sum(lot.quantity for lot in lots)


@pytest.mark.parametrize(
    ("rule", "bottles"), [(rules.RECORDED, 350), (rules.ON_HAND, 290), (rules.USABLE, 128), (rules.SELLABLE, 95)]
)
def test_each_rule_counts_what_the_worked_example_says(db, gin, rule, bottles):
    assert _total(db, gin, rule) == bottles


def test_a_later_day_and_a_single_site(db, gin):
    assert _total(db, gin, rules.USABLE, ready_by=gin[2]) == 188
    assert _total(db, gin, rules.SELLABLE, rules.at_site(InventoryItem.site_id, gin[3])) == 70


def test_planning_hub_and_the_list_still_show_the_figures_they_did(db, gin):
    org_id, output_id, _, main = gin
    supplies, _ = stock.on_hand(db, org_id, output_id, "bottles", main, None, today=TODAY)
    assert sum(s.quantity for s in supplies if s.ready_date <= TODAY) == 113
    assert sum(s.quantity for s in supplies) == 173

    product = core_bridge.Product("Gin", "", "bottles", None, "")
    assert core_bridge._available(db, org_id, {output_id: product})[output_id] == 123

    listed = InventoryRepository(db).inventory_list_totals(org_id, "final_product", None, None, non_empty_only=True)
    assert [row["quantity"] for row in listed["totals"]["quantity_by_unit"]] == ["350"]


def test_each_answer_names_its_rule_and_what_it_still_counts(db, gin):
    listed = InventoryRepository(db).inventory_list_totals(gin[0], None, None, None, non_empty_only=True)
    assert listed["totals"]["stock_rule"]["id"] == "recorded"
    assert stock.STOCK_RULE["id"] == "usable"
    assert core_bridge.STOCK_RULE["id"] == "sellable"
    assert "write-off place" in stock.STOCK_RULE["description"]
    assert "planned batches." in core_bridge.STOCK_RULE["description"].rsplit("Still counts", 1)[1]


def test_a_lot_in_another_kind_of_unit_is_a_reason_not_a_guess(db, gin):
    org_id, output_id, *_ = gin
    lots, reasons = rules.lots(
        db, org_id, rules.ON_HAND, InventoryItem.source_output_id == output_id, unit="kg", as_of=TODAY
    )
    assert lots == [] and reasons
    with pytest.raises(ValueError, match="unknown stock rule"):
        rules.lots(db, org_id, "in_stock", unit="kg", as_of=TODAY)


def test_a_linked_lot_set_aside_as_library_stock_leaves_no_warning(db, gin):
    """Review of !906: it was dropped after its unit was converted, so its unit became a planning warning."""
    org_id, output_id, _, main = gin
    lot = sources._stock(db, org_id, output_id, 5)
    lot.source_output_id, lot.unit = None, "kg"
    db.add(PlanningLotLink(org_id=org_id, lot_id=lot.id, source_output_id=output_id))
    db.flush()
    assert stock.on_hand(db, org_id, output_id, "bottles", main, None, today=TODAY)[1]
    lot.extra_data = {"library_stock": True}
    db.flush()
    assert stock.on_hand(db, org_id, output_id, "bottles", main, None, today=TODAY)[1] == []
