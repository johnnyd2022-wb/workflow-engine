"""A contract order for the spirit itself, made in full, beside what planned gin needs of it (!963 with !973)."""

from decimal import Decimal

import pytest

from app.core.db.models.execution import Execution, ExecutionStatus
from app.core.db.models.inventory_item import InventoryType
from app.features.contract_manufacturing.models import ContractOrderExecution
from app.features.planning import contract_sync
from app.features.planning.models import PlanningDemand
from tests.features.planning import test_demand_sources as sources
from tests.features.planning import test_input_demand as needs
from tests.features.planning import test_intermediates as world

demand_world = world.demand_world
base_demand_world = world.base_demand_world
still = world.still


@pytest.mark.parametrize("typed_order", [False, True])
def test_an_order_made_in_full_leaves_the_need_and_the_typed_order_as_one(db, still, typed_order):
    world._ready(still)
    _customer, order, line = sources._contract(db, still.org, still.spirit, 100)
    order.finished_goods_owner, line.unit = "customer", "L"
    db.flush()
    contract_sync.sync_contract_demand(db, still.org)
    contract = db.query(PlanningDemand).filter_by(org_id=still.org, source="contract").one()
    contract_batch, *_ = needs.batch_service.plan_demand(db, still.org, contract.id, {}, today=world.TODAY)[0]
    lot = world._spirit_lot(still, 100)
    lot.inventory_type = InventoryType.FINAL_PRODUCT.value
    db.query(Execution).filter_by(id=lot.source_execution_id).update({"status": ExecutionStatus.COMPLETED})
    db.add(
        ContractOrderExecution(
            org_id=still.org, order_id=order.id, line_id=line.id, execution_id=lot.source_execution_id
        )
    )
    db.flush()
    (gin,) = world._plan(still, still.gin, 250)
    if typed_order:
        world._plan(still, still.spirit, 100)
    needs._refresh(still)
    assert contract_batch.status == "cancelled", "the order is made"
    need = needs._need(db, still.org)
    assert need.quantity == Decimal(100)
    assert len(needs._plan_need(still)) == (0 if typed_order else 1), "the customer's goods never cover the gin"
    assert needs._refresh(still) == {"changes": [], "events": []}
    assert len(needs._live(db, still.org, still.spirit)) == 1
    row = world._check(still)[str(gin.id)]
    assert row["allocations"] == [] and len(row["waiting_for"]) == 1
