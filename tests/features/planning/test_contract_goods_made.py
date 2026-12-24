"""!963, CONTRACT-PLAN-PRODUCER-OWNED: a contract order's own finished goods cover its own demand first.

Whoever owns them. Between "batch finished" and "order completed" the demand must not look unmade, and
goods it still needs aren't the producer's spare stock. Only a surplus the producer owns is."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.db.models.execution import Execution, ExecutionStatus
from app.features.contract_manufacturing.models import (
    ContractDispatch,
    ContractDispatchLine,
    ContractOrderExecution,
    ContractOrderLine,
)
from app.features.planning import batch_service, contract_sync, promise, stock
from app.features.planning.batch_models import PlanningBatch
from app.features.planning.models import PlanningDemand
from app.features.planning.replan import replan
from tests.features.planning import test_demand_sources as sources

flask_app = sources.flask_app
base_demand_world = sources.base_demand_world
demand_world = sources.demand_world
TODAY = sources.TODAY
OWNERS = pytest.mark.parametrize("owner", ["producer", "customer"])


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


@OWNERS
@pytest.mark.parametrize("sent", [0, 200, 600])
def test_goods_already_made_for_the_order_are_not_planned_again(db, demand_world, owner, sent):
    org_id, output_id, _ = sources._setup(db, demand_world)
    order, line, demand = _order(db, org_id, output_id, 600, owner)
    lot = _made(db, org_id, output_id, line, 600)
    if sent:
        _dispatch(db, org_id, order, lot, sent)
    assert _plan(db, org_id, demand) == []


@OWNERS
@pytest.mark.parametrize("sent", [0, 100])
def test_only_what_is_still_to_make_is_planned(db, demand_world, owner, sent):
    org_id, output_id, _ = sources._setup(db, demand_world)
    order, line, demand = _order(db, org_id, output_id, 600, owner)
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

    order_ids = [extra.order_id for extra in lines]
    db.query(ContractOrder).filter(ContractOrder.org_id == org_id, ContractOrder.id.in_(order_ids)).update(
        {"customer_id": first.customer_id, "finished_goods_owner": "customer"}
    )
    db.query(ContractOrderLine).filter(
        ContractOrderLine.org_id == org_id, ContractOrderLine.order_id.in_(order_ids)
    ).delete()
    db.add_all(lines)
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


@OWNERS
def test_replan_drops_batches_a_hand_linked_batch_has_covered(db, demand_world, owner):
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, demand = _order(db, org_id, output_id, 600, owner)
    assert len(_plan(db, org_id, demand)) == 3
    _made(db, org_id, output_id, line, 400)
    replan(db, org_id, today=TODAY, trigger="test")
    live = db.query(PlanningBatch).filter(PlanningBatch.org_id == org_id, PlanningBatch.status != "cancelled")
    assert live.count() == 1  # 200 left
    assert replan(db, org_id, today=TODAY, trigger="test") == []


@OWNERS
@pytest.mark.parametrize(("yielded", "added"), [(250, 0), (240, 1)])
def test_replan_counts_a_finished_planned_batch_once(db, demand_world, owner, yielded, added):
    """By what it made: a batch that came up short leaves the order short, and replan says so."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, demand = _order(db, org_id, output_id, 500, owner)
    first, second = _plan(db, org_id, demand)
    lot = _made(db, org_id, output_id, line, yielded)
    first.status, first.execution_id = "started", lot.source_execution_id
    db.flush()
    assert [row.kind for row in replan(db, org_id, today=TODAY, trigger="test")] == ["added"] * added
    assert second.status != "cancelled"


def _spare(db, org_id, output_id):
    supplies, reasons = stock.on_hand(db, org_id, output_id, "bottles", None, None, today=TODAY)
    return sum(row.quantity for row in supplies), reasons


@pytest.mark.parametrize(
    ("made", "sent", "spare", "aside"), [(250, 0, 0, 250), (600, 0, 350, 250), (600, 100, 350, 150), (600, 250, 350, 0)]
)
def test_only_what_the_order_still_needs_is_kept_from_the_producers_stock(db, demand_world, made, sent, spare, aside):
    org_id, output_id, _ = sources._setup(db, demand_world)
    order, line, demand = _order(db, org_id, output_id, 250, owner="producer")
    lot = _made(db, org_id, output_id, line, made)
    if sent:
        _dispatch(db, org_id, order, lot, sent)
    note = f"{aside} bottles made for contract orders aren't counted as spare stock"
    assert _spare(db, org_id, output_id) == (spare, [note] if aside else [])
    assert _plan(db, org_id, demand) == []


def test_goods_the_producers_order_needs_do_not_cover_the_producers_other_demand(db, demand_world):
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, _ = _order(db, org_id, output_id, 250, owner="producer")
    _made(db, org_id, output_id, line, 250)
    assert len(_plan(db, org_id, sources._demand(db, org_id, output_id, 250, 5))) == 1


def test_goods_a_running_batch_has_recorded_for_the_order_are_not_spare(db, demand_world):
    """The batch counts as planned for the order, so what it has made so far isn't spare as well."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, demand = _order(db, org_id, output_id, 250, owner="producer")
    (batch,) = _plan(db, org_id, demand)
    lot = _made(db, org_id, output_id, line, 100, status=ExecutionStatus.IN_PROGRESS)
    batch.status, batch.execution_id = "started", lot.source_execution_id
    db.flush()
    assert _spare(db, org_id, output_id)[0] == 0


def test_a_usable_lot_is_kept_for_the_order_before_one_on_hold(db, demand_world):
    from app.core.db.models.lot_hold import LotHold

    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, _ = _order(db, org_id, output_id, 250, owner="producer")
    held = _made(db, org_id, output_id, line, 250)
    db.add(LotHold(org_id=org_id, inventory_item_id=held.id, reason="Waiting for the lab"))
    _made(db, org_id, output_id, line, 250)
    assert _spare(db, org_id, output_id)[0] == 0


@pytest.mark.parametrize("status", ["cancelled", "completed"])
def test_goods_left_when_the_order_is_over_are_spare_again(db, demand_world, status):
    org_id, output_id, _ = sources._setup(db, demand_world)
    order, line, _ = _order(db, org_id, output_id, 250, owner="producer")
    _made(db, org_id, output_id, line, 250)
    order.status = status
    db.flush()
    contract_sync.sync_contract_demand(db, org_id)
    assert _spare(db, org_id, output_id) == (250, [])


def test_another_organisations_order_keeps_nothing_back(db, demand_world):
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, _ = _order(db, org_id, output_id, 250, owner="producer")
    _made(db, org_id, output_id, line, 250)
    assert stock.set_aside(db, uuid4(), output_id, "bottles", today=TODAY) == {}


@OWNERS
def test_an_order_made_by_hand_linked_batches_says_so(db, demand_world, owner):
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, _ = _order(db, org_id, output_id, 250, owner)
    _made(db, org_id, output_id, line, 200)
    assert promise.line_dates(db, org_id, [line.id])[str(line.id)]["reason"] == "Not planned yet"
    _made(db, org_id, output_id, line, 50)
    dates = promise.line_dates(db, org_id, [line.id])[str(line.id)]
    assert (dates["reason"], dates["done"]) == ("Made and finished", "fulfilled")


@OWNERS
def test_a_planned_batch_still_running_counts_once(db, demand_world, owner):
    """Some of its goods are recorded already; the batch still counts as planned, not as made too."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, demand = _order(db, org_id, output_id, 500, owner)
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


def _expired(db, lot):
    """Good on the day the order was due, out of date now."""
    lot.expiry_date = TODAY - timedelta(days=14)
    db.flush()


@OWNERS
def test_an_overdue_order_whose_goods_have_expired_is_planned_again(db, demand_world, owner):
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, demand = _order(db, org_id, output_id, 250, owner, due_in_days=-23)
    _expired(db, _made(db, org_id, output_id, line, 250))
    assert promise.line_dates(db, org_id, [line.id])[str(line.id)]["reason"] == "Not planned yet"
    assert len(_plan(db, org_id, demand)) == 1


@OWNERS
def test_a_good_lot_covers_an_overdue_order_when_an_older_one_has_expired(db, demand_world, owner):
    org_id, output_id, _ = sources._setup(db, demand_world)
    _, line, demand = _order(db, org_id, output_id, 250, owner, due_in_days=-23)
    _expired(db, _made(db, org_id, output_id, line, 250))
    _made(db, org_id, output_id, line, 100)
    assert _spare(db, org_id, output_id)[0] == 0
    (batch,) = _plan(db, org_id, demand)
    assert Decimal(batch.snapshot["covered_quantity"]) == 100


@OWNERS
def test_goods_sent_before_they_expired_still_count(db, demand_world, owner):
    org_id, output_id, _ = sources._setup(db, demand_world)
    order, line, demand = _order(db, org_id, output_id, 250, owner, due_in_days=-23)
    lot = _made(db, org_id, output_id, line, 250)
    _dispatch(db, org_id, order, lot, 250)
    _expired(db, lot)
    assert promise.line_dates(db, org_id, [line.id])[str(line.id)]["reason"] == "Made and finished"
    assert _plan(db, org_id, demand) == []
