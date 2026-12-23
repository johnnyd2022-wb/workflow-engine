"""!963: a contract order's own finished goods cover its own demand, and nothing else.

Its customer owns them, so they left the producer's stock; between "batch finished" and "order
completed" the demand must not look unmade."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.core.db.models.execution import Execution, ExecutionStatus
from app.features.contract_manufacturing.models import (
    ContractDispatch,
    ContractDispatchLine,
    ContractOrderExecution,
    ContractOrderLine,
)
from app.features.planning import batch_service, contract_sync
from app.features.planning.batch_models import PlanningBatch
from app.features.planning.models import PlanningDemand
from app.features.planning.replan import replan
from tests.features.planning import test_demand_sources as sources

flask_app = sources.flask_app
base_demand_world = sources.base_demand_world
demand_world = sources.demand_world
TODAY = sources.TODAY


def _order(db, org_id, output_id, quantity, owner="customer", **kwargs):
    customer, order, line = sources._contract(db, org_id, output_id, quantity, **kwargs)
    order.finished_goods_owner = owner
    contract_sync.sync_contract_demand(db, org_id)
    return order, line, _demand_of(db, org_id, line)


def _demand_of(db, org_id, line):
    return (
        db.query(PlanningDemand)
        .filter(PlanningDemand.org_id == org_id, PlanningDemand.source_ref == str(line.id))
        .one()
    )


def _made(db, org_id, output_id, line, quantity, status=ExecutionStatus.COMPLETED):
    """A batch linked to the line by hand that made ``quantity``."""
    lot = sources._stock(db, org_id, output_id, quantity)
    db.query(Execution).filter(Execution.org_id == org_id, Execution.id == lot.source_execution_id).update(
        {"status": status}
    )
    db.add(
        ContractOrderExecution(
            org_id=org_id, order_id=line.order_id, line_id=line.id, execution_id=lot.source_execution_id
        )
    )
    db.flush()
    return lot


def _dispatch(db, org_id, order, lot, quantity):
    from app.core.domain.inventory_quantity_guard import InventoryQuantityWriteReason, allow_inventory_quantity_write

    row = ContractDispatch(
        org_id=org_id,
        order_id=order.id,
        treatment="removal",
        destination_name="Brand",
        moved_at=datetime.now(UTC),
        carrier="Van",
    )
    db.add(row)
    db.flush()
    db.add(
        ContractDispatchLine(
            org_id=org_id,
            dispatch_id=row.id,
            inventory_item_id=lot.id,
            product_name=lot.name,
            quantity=Decimal(quantity),
            unit=lot.unit,
        )
    )
    with allow_inventory_quantity_write(InventoryQuantityWriteReason.CONTRACT_DISPATCH):
        lot.quantity = lot.quantity - Decimal(quantity)
        db.flush()


def _plan(db, org_id, demand):
    rows, _ = batch_service.plan_demand(db, org_id, demand.id, {}, today=TODAY)
    return rows


@pytest.mark.parametrize("sent", [0, 200, 600])
def test_goods_already_made_for_the_order_are_not_planned_again(db, demand_world, sent):
    org_id, output_id, _ = sources._setup(db, demand_world)
    order, line, demand = _order(db, org_id, output_id, 600)
    lot = _made(db, org_id, output_id, line, 600)
    if sent:
        _dispatch(db, org_id, order, lot, sent)
    assert _plan(db, org_id, demand) == []


@pytest.mark.parametrize("sent", [0, 100])
def test_only_what_is_still_to_make_is_planned(db, demand_world, sent):
    org_id, output_id, _ = sources._setup(db, demand_world)
    order, line, demand = _order(db, org_id, output_id, 600)
    lot = _made(db, org_id, output_id, line, 200)
    if sent:
        _dispatch(db, org_id, order, lot, sent)
    rows = _plan(db, org_id, demand)
    assert len(rows) == 2  # 400 left, in batches of 250
    assert Decimal(rows[0].snapshot["covered_quantity"]) == 200
    assert Decimal(rows[0].snapshot["shortfall_quantity"]) == 400


def test_a_finished_order_does_not_take_what_is_planned_for_the_customers_next_one(db, demand_world):
    org_id, output_id, _ = sources._setup(db, demand_world)
    first, line, first_demand = _order(db, org_id, output_id, 150, due_in_days=10)
    # Another line of the customer's is planned with 100 to spare. A third, due after the finished one,
    # needs exactly that.
    lines = [
        ContractOrderLine(
            org_id=org_id,
            order_id=sources._contract(db, org_id, output_id, 1, due_in_days=days)[1].id,
            product_name="Gin",
            quantity=Decimal(quantity),
            unit="bottles",
            materials_source="producer",
            source_output_id=output_id,
        )
        for quantity, days in ((150, 9), (100, 11))
    ]
    from app.features.contract_manufacturing.models import ContractOrder

    for extra in lines:
        db.query(ContractOrder).filter(ContractOrder.org_id == org_id, ContractOrder.id == extra.order_id).update(
            {"customer_id": first.customer_id, "finished_goods_owner": "customer"}
        )
        db.query(ContractOrderLine).filter(
            ContractOrderLine.org_id == org_id, ContractOrderLine.order_id == extra.order_id
        ).delete()
        db.add(extra)
    db.flush()
    db.expire_all()
    contract_sync.sync_contract_demand(db, org_id)
    _made(db, org_id, output_id, line, 150)
    second, third = (_demand_of(db, org_id, row) for row in lines)
    assert len(_plan(db, org_id, second)) == 1
    assert _plan(db, org_id, third) == []


def test_the_goods_cover_no_other_demand(db, demand_world):
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, _ = _order(db, org_id, output_id, 100)
    _made(db, org_id, output_id, line, 600)  # far more than was ordered
    own = sources._demand(db, org_id, output_id, 250, 5)
    assert len(_plan(db, org_id, own)) == 1
    _, _, other = _order(db, org_id, output_id, 250)
    assert len(_plan(db, org_id, other)) == 1


def test_a_contract_demand_never_competes_with_the_producers_own(db, demand_world):
    """The contract demand is due first, but it is another owner's: the producer's stock is untouched."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, _ = _order(db, org_id, output_id, 600, due_in_days=1)
    _made(db, org_id, output_id, line, 600)
    sources._stock(db, org_id, output_id, 250)
    assert _plan(db, org_id, sources._demand(db, org_id, output_id, 250, 5)) == []


def test_replan_drops_batches_a_hand_linked_batch_has_covered(db, demand_world):
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, demand = _order(db, org_id, output_id, 600)
    assert len(_plan(db, org_id, demand)) == 3
    _made(db, org_id, output_id, line, 400)
    replan(db, org_id, today=TODAY, trigger="test")
    live = db.query(PlanningBatch).filter(PlanningBatch.org_id == org_id, PlanningBatch.status != "cancelled")
    assert live.count() == 1  # 200 left
    assert replan(db, org_id, today=TODAY, trigger="test") == []


@pytest.mark.parametrize(("yielded", "added"), [(250, 0), (240, 1)])
def test_replan_counts_a_finished_planned_batch_once(db, demand_world, yielded, added):
    """By what it made: a batch that came up short leaves the order short, and replan says so."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, demand = _order(db, org_id, output_id, 500)
    first, second = _plan(db, org_id, demand)
    lot = _made(db, org_id, output_id, line, yielded)
    first.status, first.execution_id = "started", lot.source_execution_id
    db.flush()
    assert [row.kind for row in replan(db, org_id, today=TODAY, trigger="test")] == ["added"] * added
    assert second.status != "cancelled"


def test_a_producer_owned_order_plans_as_it_did_before(db, demand_world):
    """Its goods are still the producer's stock, so they can't cover the order as well."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, demand = _order(db, org_id, output_id, 250, owner="producer")
    _made(db, org_id, output_id, line, 250)
    assert _plan(db, org_id, sources._demand(db, org_id, output_id, 250, 5)) == []
    assert len(_plan(db, org_id, demand)) == 1


def test_a_planned_batch_still_running_counts_once(db, demand_world):
    """Some of its goods are recorded already; the batch still counts as planned, not as made too."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, demand = _order(db, org_id, output_id, 500)
    first, second = _plan(db, org_id, demand)
    lot = _made(db, org_id, output_id, line, 250, status=ExecutionStatus.IN_PROGRESS)
    first.status, first.execution_id = "started", lot.source_execution_id
    db.flush()
    assert replan(db, org_id, today=TODAY, trigger="test") == []
    assert second.status != "cancelled"


def test_goods_on_hold_still_cover_the_order_and_out_of_date_ones_do_not(db, demand_world):
    from app.core.db.models.lot_hold import LotHold

    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, demand = _order(db, org_id, output_id, 250)
    lot = _made(db, org_id, output_id, line, 250)
    db.add(LotHold(org_id=org_id, inventory_item_id=lot.id, reason="Waiting for the lab"))
    db.flush()
    assert _plan(db, org_id, demand) == []
    lot.expiry_date = demand.due_date - timedelta(days=1)
    db.flush()
    assert len(_plan(db, org_id, demand)) == 1
