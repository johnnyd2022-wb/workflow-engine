"""What planned batches need from another workflow becomes demand (S2S-PLAN-INTERMEDIATES-DEMAND).

The world is ``test_intermediates``: 250 bottles of gin need 100 L of spirit, which its own workflow distils
100 L at a time.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.db.models.execution import ExecutionStatus
from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.step import Step
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.core.utils.time import utc_now
from app.features.planning import batch_service, demand_service
from app.features.planning.batch_models import PlanningBatch
from app.features.planning.input_sync import SHARED, replan_with_inputs, sync_input_demand
from app.features.planning.models import PlanningDemand, PlanningStockTarget
from tests.features.planning import test_batches as fixtures
from tests.features.planning import test_demand_sources as sources
from tests.features.planning import test_intermediates as world
from tests.features.planning import test_material_adapter as clients

demand_world = world.demand_world
base_demand_world = world.base_demand_world
still = world.still
board_clients = clients.board_clients
base_board_clients = clients.base_board_clients
demand_clients = clients.demand_clients
flask_app = clients.flask_app
sales = sources.sales
TODAY = world.TODAY


def _refresh(still):
    return replan_with_inputs(still.db, still.org, today=TODAY, trigger="page_load")


def _need(db, org_id):
    return db.query(PlanningDemand).filter_by(org_id=org_id, source="input").one_or_none()


def _live(db, org_id, output):
    return (
        db.query(PlanningBatch)
        .filter(PlanningBatch.org_id == org_id, PlanningBatch.source_output_id == output)
        .filter(PlanningBatch.status.in_(("blocked", "planned")))
        .order_by(PlanningBatch.batch_number)
        .all()
    )


def _plan_need(still):
    rows, _ = batch_service.plan_demand(still.db, still.org, _need(still.db, still.org).id, {}, today=TODAY)
    return rows


def _start(still, batch, status=ExecutionStatus.IN_PROGRESS):
    execution = ExecutionRepository(still.db).create_execution(still.org, batch.process_id, commit=False)
    execution.status = status
    batch.status, batch.execution_id = "started", execution.id
    still.db.flush()
    return still.db.query(ExecutionStep).filter(ExecutionStep.execution_id == execution.id).one()


def test_planned_batches_ask_for_what_they_need_and_nobody_plans_it_for_them(db, still):
    world._ready(still)
    _refresh(still)
    assert _need(db, still.org) is None
    batches = world._plan(still, still.gin, 500, due=9)
    batches[0].priority = 40
    db.flush()
    for _ in range(3):
        _refresh(still)
    need = _need(db, still.org)
    assert (need.reference, need.quantity, need.unit, need.status) == (
        "Needed by 2 planned batches",
        Decimal(200),
        "L",
        "open",
    )
    assert need.source_output_id == still.spirit and need.priority == 40 and need.source_note is None
    assert need.due_date == min(row.proposed_start_date for row in batches)
    assert _live(db, still.org, still.spirit) == [], "a person plans it"
    assert len(_plan_need(still)) == 2
    assert _refresh(still) == {"changes": [], "events": []}, "settled"


def test_stock_on_hand_comes_off_when_it_is_planned(db, still):
    world._ready(still)
    world._spirit_lot(still, 100)
    world._plan(still, still.gin, 500)
    _refresh(still)
    assert _need(db, still.org).quantity == Decimal(200)
    assert len(_plan_need(still)) == 1


def test_another_unit_is_converted(db, still):
    still.bottle.inputs = [{**still.bottle.inputs[0], "quantity": "90000", "unit": "mL"}]
    db.flush()
    world._ready(still)
    world._plan(still, still.gin, 250)
    _refresh(still)
    need = _need(db, still.org)
    assert (need.quantity, need.unit) == (Decimal(90), "L")


def test_cancelling_or_shrinking_the_gin_lowers_the_spirit(db, still):
    world._ready(still)
    first, second, third = world._plan(still, still.gin, 750)
    _refresh(still)
    assert len(_plan_need(still)) == 3
    first.status = "cancelled"
    gin = db.get(PlanningDemand, second.demand_id)
    gin.quantity = Decimal(500)
    db.flush()
    _refresh(still)
    assert _need(db, still.org).quantity == Decimal(200) and len(_live(db, still.org, still.spirit)) == 2
    gin.quantity = Decimal(250)
    db.flush()
    result = _refresh(still)
    assert _need(db, still.org).quantity == Decimal(100) and len(_live(db, still.org, still.spirit)) == 1
    demand_service.cancel_demand(db, still.org, gin.id)
    result = sync_input_demand(db, still.org)
    assert _need(db, still.org).status == "fulfilled" and _live(db, still.org, still.spirit) == []
    assert [event.reason for event in result["events"]] == ["No planned batch needs it any more"]


@pytest.mark.parametrize("order_first", [True, False])
def test_an_order_typed_for_the_spirit_and_the_gin_that_needs_it_are_one_need(db, still, order_first):
    world._ready(still)
    world._plan(still, still.gin, 250)
    order = demand_service.create_demand(
        db, still.org, fixtures.payload(still.spirit, quantity="100", due_date=(TODAY + timedelta(3)).isoformat())
    )
    _refresh(still)
    need = _need(db, still.org)
    assert need.quantity == Decimal(100) and need.source_note == SHARED
    both = [order, need] if order_first else [need, order]
    planned = [batch_service.plan_demand(db, still.org, row.id, {}, today=TODAY)[0] for row in both]
    assert [len(rows) for rows in planned] == [1, 0]
    _refresh(still)
    assert len(_live(db, still.org, still.spirit)) == 1


def test_the_larger_of_an_order_and_the_need_is_made(db, still):
    world._ready(still)
    world._plan(still, still.spirit, 100)
    world._plan(still, still.gin, 750)
    _refresh(still)
    assert len(_plan_need(still)) == 2, "300 L needed, 100 of it on the order"
    assert _refresh(still) == {"changes": [], "events": []}
    assert len(_live(db, still.org, still.spirit)) == 3


def test_stock_cover_counts_the_larger_of_an_order_and_the_need(db, still, sales):
    world._ready(still)
    sales({}, {})
    db.add(PlanningStockTarget(org_id=still.org, source_output_id=still.spirit, weeks_of_cover=4))
    world._plan(still, still.spirit, 100)
    gin = world._plan(still, still.gin, 500)

    def ordered():
        rows = sources._cover(db, still.org)["products"]
        return next(Decimal(row["ordered"]) for row in rows if row["source_output_id"] == str(still.spirit))

    assert ordered() == 100
    _refresh(still)
    assert ordered() == 200
    for batch in gin:
        batch.status = "cancelled"
    db.flush()
    sync_input_demand(db, still.org)
    assert ordered() == 100


def test_sales_of_the_spirit_are_made_on_top(db, still):
    world._ready(still)
    db.add(
        PlanningDemand(
            org_id=still.org,
            reference="Sold",
            source="sale",
            source_ref=f"sale:{still.spirit}",
            source_output_id=still.spirit,
            quantity=100,
            unit="L",
            due_date=TODAY,
        )
    )
    world._spirit_lot(still, 100)
    world._plan(still, still.gin, 250, due=9)
    _refresh(still)
    assert len(_plan_need(still)) == 1, "the 100 L in stock are sold"


def test_workflows_that_feed_each_other_ask_for_nothing(db, still):
    still.distil.inputs = [{"name": "Gin", "quantity": "250", "unit": "bottles", "source_output_id": str(still.gin)}]
    db.flush()
    world._ready(still)
    world._plan(still, still.gin, 250)
    world._plan(still, still.spirit, 100)
    for _ in range(3):
        assert _refresh(still) == {"changes": [], "events": []}
    assert _need(db, still.org) is None
    assert db.query(PlanningBatch).filter_by(org_id=still.org).count() == 2


def test_a_started_batch_needs_its_spirit_until_it_has_taken_it(db, still):
    world._ready(still)
    (gin,) = world._plan(still, still.gin, 250)
    _refresh(still)
    step = _start(still, gin)
    _refresh(still)
    assert _need(db, still.org).status == "open"
    step.completed_at = utc_now()
    db.flush()
    _refresh(still)
    assert _need(db, still.org).status == "fulfilled"


def test_a_finished_spirit_batch_counts_as_stock_not_twice(db, still):
    world._ready(still)
    world._plan(still, still.gin, 500)
    _refresh(still)
    first, _second = _plan_need(still)
    step = _start(still, first, ExecutionStatus.COMPLETED)
    lot = world._spirit_lot(still, 100)
    lot.source_execution_id, lot.source_execution_step_id = step.execution_id, step.id
    db.flush()
    _refresh(still)
    assert len(_live(db, still.org, still.spirit)) == 1


def test_a_cancelled_need_returns_only_for_batches_planned_later(db, still):
    world._ready(still)
    world._plan(still, still.gin, 250)
    _refresh(still)
    demand_service.cancel_demand(db, still.org, _need(db, still.org).id)
    _refresh(still)
    assert _need(db, still.org).status == "cancelled"
    world._plan(still, still.gin, 250)
    _refresh(still)
    need = _need(db, still.org)
    assert (need.status, need.quantity) == ("open", Decimal(100))


def test_another_business_never_gets_or_sees_the_need(db, still):
    theirs = db.query(Step).filter(Step.org_id == still.other).one()
    theirs.inputs = [{"name": "Spirit", "quantity": "5", "unit": "L", "source_output_id": str(still.spirit)}]
    db.flush()
    world._ready(still)
    world._plan(still, still.gin, 250)
    _refresh(still)
    assert sync_input_demand(db, still.other) == {"changes": [], "events": []}
    assert _need(db, still.other) is None and _need(db, still.org) is not None


def test_planning_and_cancelling_on_the_page_update_the_need_at_once(db, board_clients):
    client, org_id, gin = board_clients[0]
    here = world.add_still(db, org_id, gin)
    world._ready(here)
    demand = demand_service.create_demand(db, org_id, fixtures.payload(gin, quantity="250"))
    db.commit()
    assert client.post(f"/api/core/planner/demands/{demand.id}/plan", json={}).status_code in (200, 201)
    listed = client.get("/api/core/planner/demands").get_json()["demands"]
    (need,) = [row for row in listed if row["source"] == "input"]
    assert (need["reference"], need["status"]) == ("Needed by 1 planned batch", "open")
    assert client.post(f"/api/core/planner/demands/{demand.id}/cancel", json={}).status_code == 200
    db.expire_all()
    assert _need(db, org_id).status == "fulfilled"
