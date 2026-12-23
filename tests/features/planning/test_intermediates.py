"""A planned batch whose input another workflow makes (S2S-PLAN-INTERMEDIATES).

The gin's workflow bottles 250 bottles from 100 L of spirit; the spirit's own workflow distils 100 L in two
days. The gin is found spirit by the output's id: in stock first, then from spirit batches on the plan.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.db.models.execution import ExecutionStatus
from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.process import Process
from app.core.db.models.step import Step
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.planning import batch_service, demand_service, start_service
from app.features.planning import material_adapter as adapter
from app.features.planning.batch_models import PlanningBatch
from tests.features.planning import test_batches as fixtures
from tests.features.planning import test_demand_sources as sources

demand_world = fixtures.demand_world
base_demand_world = fixtures.base_demand_world
TODAY = fixtures.TODAY
FIVE_DAYS = {"enabled": True, "mode": "fixed_duration", "duration_value": 5, "duration_unit": "days"}


def _setting(db, org_id, step, output_id, quantity):
    fixtures.native_recipe(db, org_id, step.process_id)
    batch_service.save_setting(
        db,
        org_id,
        step.process_id,
        {
            "source_output_id": str(output_id),
            "batch_quantity": str(quantity),
            "steps": [{"step_id": str(step.id), "duration_minutes": 60, "waiting_minutes": 2820}],
            "expected_revision": 0,
        },
    )


@pytest.fixture
def still(db, demand_world):
    org_id, other, outputs = demand_world
    return add_still(db, org_id, outputs[org_id], other=other, other_gin=outputs[other])


def add_still(db, org_id, gin, **extra):
    """Give the org a workflow that distils the spirit its gin workflow now needs."""
    bottle = db.query(Step).filter(Step.org_id == org_id).one()
    spirit = uuid4()
    process = Process(id=uuid4(), org_id=org_id, name="Distil spirit", is_draft=False)
    db.add(process)
    db.flush()
    distil = Step(
        org_id=org_id,
        process_id=process.id,
        step_number=1,
        position=1000,
        name="Distil",
        outputs=[{"id": str(spirit), "name": "Neutral spirit", "quantity": 100, "unit": "L"}],
        inputs=[],
        execution_prompts=[],
    )
    db.add(distil)
    bottle.inputs = [{"name": "Neutral spirit", "quantity": "100", "unit": "L", "source_output_id": str(spirit)}]
    db.flush()
    return SimpleNamespace(db=db, org=org_id, gin=gin, spirit=spirit, bottle=bottle, distil=distil, **extra)


def _ready(still):
    _setting(still.db, still.org, still.distil, still.spirit, 100)
    _setting(still.db, still.org, still.bottle, still.gin, 250)


def _plan(still, output, quantity, due=0):
    demand = demand_service.create_demand(
        still.db,
        still.org,
        fixtures.payload(output, quantity=str(quantity), due_date=(TODAY + timedelta(days=due)).isoformat()),
    )
    rows, _ = batch_service.plan_demand(still.db, still.org, demand.id, {}, today=TODAY)
    return rows


def _spirit_lot(still, quantity=100, **extra):
    execution = ExecutionRepository(still.db).create_execution(still.org, still.distil.process_id, commit=False)
    step = still.db.query(ExecutionStep).filter(ExecutionStep.execution_id == execution.id).first()
    lot = InventoryRepository(still.db).create_inventory_item(
        org_id=still.org,
        name="Anything at all",
        quantity=str(quantity),
        unit=extra.pop("unit", "L"),
        inventory_type="work_in_progress",
        source_execution_id=execution.id,
        source_execution_step_id=step.id,
        source_output_id=still.spirit,
        commit=False,
        **extra,
    )
    still.db.flush()
    return lot


def _check(still):
    adapter.assess(still.db, still.org, {}, today=TODAY)
    return {row["batch_id"]: row for row in adapter.latest(still.db, still.org)["batches"]}


def _blockers(still, batch):
    return start_service.evaluate_start(still.db, still.org, batch).blockers


def test_spirit_in_stock_is_held_by_its_output_and_the_batch_can_start(db, still):
    _ready(still)
    lot = _spirit_lot(still, 150)
    first, second = _plan(still, still.gin, 500)
    rows = _check(still)
    assert rows[str(first.id)]["material_status"] == "on_time"
    assert [(a["lot_id"], a["lot_quantity"], a["lot_unit"]) for a in rows[str(first.id)]["allocations"]] == [
        (str(lot.id), "100", "L")
    ]
    assert _blockers(still, first) == () and adapter.SHORT not in first.blockers
    # 50 L are left for the second: short, by name, with who makes it.
    (short,) = rows[str(second.id)]["shortages"]
    assert (short["material"], short["quantity"], short["unit"], short["made_by"]) == (
        "Neutral spirit",
        "50",
        "L",
        "Distil spirit",
    )
    assert _blockers(still, second) == (adapter.SHORT,)
    held = adapter.commitments_for_items(db, still.org, [lot.id])
    assert [row["batch_id"] for row in held[str(lot.id)]] == [str(first.id)]
    assert lot.quantity == Decimal(150), "held, not taken"
    text = str(rows[str(second.id)]["reasons"])
    assert str(still.spirit) not in text and str(lot.id) not in text


def test_held_expired_foreign_or_other_stock_is_not_spirit(db, still):
    from app.core.services.lot_holds import place_hold

    _ready(still)
    place_hold(db, still.org, _spirit_lot(still).id, "Off taste", None)
    _spirit_lot(still, expiry_date=TODAY - timedelta(days=1))
    # Another business's lot, hostile enough to carry this spirit's output id.
    sources._stock(db, still.other, still.other_gin, 600, forged_output=still.spirit).unit = "L"
    raw = InventoryRepository(db).create_inventory_item(
        org_id=still.org, name="Neutral spirit", quantity="500", unit="L", inventory_type="raw_material", commit=False
    )
    db.flush()
    (batch,) = _plan(still, still.gin, 250)
    row = _check(still)[str(batch.id)]
    assert row["material_status"] == "blocked" and row["allocations"] == []
    assert row["shortages"][0]["quantity"] == "100", f"a bought lot of the same name ({raw.name}) isn't it either"


def test_the_batch_waits_for_a_planned_spirit_batch_and_starts_only_once_it_is_made(db, still):
    _ready(still)
    (gin,) = _plan(still, still.gin, 250)
    (spirit,) = _plan(still, still.spirit, 100)
    assert gin.proposed_start_date == spirit.proposed_start_date == TODAY
    row = _check(still)[str(gin.id)]
    ready = TODAY + timedelta(days=2)
    assert (row["material_status"], row["material_start_date"]) == ("delayed", ready.isoformat())
    (waiting,) = row["waiting_for"]
    assert (waiting["batch_id"], waiting["material"], waiting["quantity"]) == (str(spirit.id), "Neutral spirit", "100")
    assert row["allocations"] == [] and adapter.WAITING in gin.blockers
    assert row["shortages"] == [], "the planned batch covers it, so nobody is told to make more"
    assert _blockers(still, gin) == (
        f"Neutral spirit is still to be made by {waiting['batch']}; check materials again once it's in stock",
    )
    assert not start_service.can_start_batch(db, still.org, gin)

    spirit.status = "cancelled"
    lot = _spirit_lot(still)
    row = _check(still)[str(gin.id)]
    assert row["waiting_for"] == [] and row["allocations"][0]["lot_id"] == str(lot.id)
    assert adapter.WAITING not in gin.blockers and _blockers(still, gin) == ()


def test_one_planned_batch_is_promised_once(db, still):
    _ready(still)
    gin = _plan(still, still.gin, 500)
    _plan(still, still.spirit, 100)
    rows = _check(still)
    assert sorted(rows[str(batch.id)]["material_status"] for batch in gin) == ["blocked", "delayed"]


def test_a_spirit_batch_short_of_its_own_materials_promises_nothing(db, still):
    still.distil.inputs = [{"name": "Wheat", "quantity": "40", "unit": "kg"}]
    db.flush()
    _ready(still)
    (gin,) = _plan(still, still.gin, 250)
    (spirit,) = _plan(still, still.spirit, 100)
    rows = _check(still)
    assert rows[str(spirit.id)]["material_status"] == "blocked"
    assert rows[str(gin.id)]["material_status"] == "blocked" and rows[str(gin.id)]["waiting_for"] == []


def test_a_batch_short_of_something_else_is_not_told_to_make_spirit_already_planned(db, still):
    still.bottle.inputs = [*still.bottle.inputs, {"name": "Corks", "quantity": "250", "unit": "units"}]
    db.flush()
    _ready(still)
    (gin,) = _plan(still, still.gin, 250)
    _plan(still, still.spirit, 100)
    row = _check(still)[str(gin.id)]
    assert row["material_status"] == "blocked"
    assert [short["material"] for short in row["shortages"]] == ["Corks"]


def test_a_started_spirit_batch_counts_until_its_lot_is_in_stock(db, still):
    _ready(still)
    gin = _plan(still, still.gin, 500)
    (spirit,) = _plan(still, still.spirit, 100)
    lot = _spirit_lot(still)
    execution = ExecutionRepository(db).create_execution(still.org, still.distil.process_id, commit=False)
    execution.status = ExecutionStatus.IN_PROGRESS
    spirit.status, spirit.execution_id = "started", execution.id
    db.flush()
    rows = _check(still)
    assert [rows[str(batch.id)]["material_status"] for batch in gin] == ["on_time", "delayed"]

    lot.source_execution_id = execution.id  # the lot is this batch's: not a second 100 L
    db.flush()
    rows = _check(still)
    assert [rows[str(batch.id)]["material_status"] for batch in gin] == ["on_time", "blocked"]


def test_workflows_that_feed_each_other_only_use_what_is_in_stock(db, still):
    still.distil.inputs = [{"name": "Gin", "quantity": "1", "unit": "bottles", "source_output_id": str(still.gin)}]
    db.flush()
    _ready(still)
    (gin,) = _plan(still, still.gin, 250)
    (spirit,) = _plan(still, still.spirit, 100)
    rows = _check(still)
    assert {row["material_status"] for row in rows.values()} == {"blocked"}
    _spirit_lot(still)
    rows = _check(still)
    assert rows[str(gin.id)]["material_status"] == "on_time"
    assert rows[str(spirit.id)]["material_status"] == "blocked", "the gin isn't made yet"


def test_resting_spirit_delays_the_batch_until_its_ready_date(db, still):
    still.distil.outputs = [{**still.distil.outputs[0], "extra_data": {"ready_date": FIVE_DAYS}}]
    db.flush()
    _ready(still)
    lot = _spirit_lot(still)
    from app.core.utils.time import utc_now

    step = db.get(ExecutionStep, lot.source_execution_step_id)
    step.completed_at = utc_now()
    db.flush()
    (batch,) = _plan(still, still.gin, 250)
    row = _check(still)[str(batch.id)]
    assert row["material_status"] == "delayed" and row["allocations"][0]["lot_id"] == str(lot.id)
    (reason,) = _blockers(still, batch)
    assert reason.startswith("The Anything at all lot isn't ready until ")


def test_an_input_nothing_makes_any_more_says_so(db, still):
    still.bottle.inputs = [{**still.bottle.inputs[0], "source_output_id": str(uuid4())}]
    db.flush()
    _ready(still)
    (batch,) = _plan(still, still.gin, 250)
    row = _check(still)[str(batch.id)]
    assert row["reasons"] == [
        "Neutral spirit is made by another workflow that can't be found now; review this workflow's inputs"
    ]
    assert db.query(PlanningBatch).filter_by(id=batch.id).one().blockers[0] == adapter.SHORT
