"""A lot counts as planning supply from its Ready Date (wb PLANNING-LOT-READINESS).

Spec .agents/specs/production-planning.md section 1, AC-P18 to AC-P21. The planner reads a lot's
Ready Date through the same rule the execution consumption guard and the output ready-date check
use (`output_ready_date_check.resolve_lot_ready_instant`): a fixed wait counted from when the
producing step actually completed, or a date recorded at execution. A resting lot is not stock
today; it arrives in the run-out walk, in netting and in a promise on its ready date, the way a
planned batch does. A lot whose output has a ready-date rule but no date yet is not counted, and
the row says so.

Times are built from local noon, so the planning day (the server's local date) is the same under
TZ=UTC and NZ time.
"""

from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

import pytest
from sqlalchemy.orm.attributes import flag_modified

from app.core.db.models.execution_step import ExecutionStep
from app.core.db.models.step import Step
from app.features.planning import batch_service, forecast_service, promise, stock
from tests.features.planning import test_demand_sources as sources

flask_app = sources.flask_app
base_demand_world = sources.base_demand_world
demand_world = sources.demand_world
sales = sources.sales

TODAY = sources.TODAY


def _local_noon(days_from_today):
    """Noon on a local calendar day, as a UTC instant (how completed_at is stored)."""
    return datetime.combine(TODAY + timedelta(days=days_from_today), time(12)).astimezone().astimezone(UTC)


def _rest(db, org_id, output_id, rule):
    """Give the workflow output a ready-date rule (as Process Design saves it)."""
    step = db.query(Step).filter(Step.org_id == org_id).first()
    outputs = []
    for output in step.outputs:
        if str(output.get("id")) == str(output_id):
            extra = dict(output.get("extra_data") or {})
            extra["ready_date"] = rule
            output = {**output, "extra_data": extra}
        outputs.append(output)
    step.outputs = outputs
    flag_modified(step, "outputs")
    db.flush()


THREE_WEEKS = {"enabled": True, "mode": "fixed_duration", "duration_value": 3, "duration_unit": "weeks"}


def _bottled(db, org_id, output_id, quantity, completed_days_from_today):
    """A lot whose producing step (bottling) completed at local noon on that day."""
    lot = sources._stock(db, org_id, output_id, quantity)
    step = (
        db.query(ExecutionStep)
        .filter(ExecutionStep.org_id == org_id, ExecutionStep.id == lot.source_execution_step_id)
        .one()
    )
    step.completed_at = _local_noon(completed_days_from_today)
    db.flush()
    return lot


def _selling_ten_a_week(db, org_id, output_id, sales):
    sources._mapping(db, org_id, output_id)
    sales({org_id: [sources._sale(7 * k + 1, 10) for k in range(12)]}, {org_id: TODAY - timedelta(days=90)})


def test_ac_p18_a_lot_resting_three_weeks_is_not_stock_today(db, demand_world, sales):
    """Bottled with a three-week wait. 20 bottled 30 days ago are ready (since day -9); 100
    bottled today are ready on day 21. Selling 10 a week, the 20 last 14 days: it runs out on
    **day 14**, before the resting 100 arrive. Counting the 100 as stock today said day 84."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    _selling_ten_a_week(db, org_id, output_id, sales)
    _rest(db, org_id, output_id, THREE_WEEKS)
    _bottled(db, org_id, output_id, 20, -30)
    _bottled(db, org_id, output_id, 100, 0)

    cover = sources._cover(db, org_id)
    (row,) = cover["products"]

    assert row["runs_out_on"] == (TODAY + timedelta(days=14)).isoformat()
    assert (row["on_hand"], row["resting"], row["available"]) == ("20", "100", "120")
    ready = TODAY + timedelta(days=21)
    assert row["resting_note"] == f"100 bottles resting until {sources._day(ready)}"
    assert row["resting_note"] in row["sentence"]
    assert cover["availability_rule"] == stock.AVAILABILITY_RULE


def test_ac_p18_a_resting_lot_restocks_the_run_out_walk_on_its_ready_date(db, demand_world, sales):
    """Bottled 7 days ago, so ready on day 14, the way a planned batch arrives (P2). 20 ready
    now last until day 14; the 100 arrive that day and last 70 more: **day 84**."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    _selling_ten_a_week(db, org_id, output_id, sales)
    _rest(db, org_id, output_id, THREE_WEEKS)
    _bottled(db, org_id, output_id, 20, -30)
    _bottled(db, org_id, output_id, 100, -7)

    (row,) = sources._cover(db, org_id)["products"]

    assert row["runs_out_on"] == (TODAY + timedelta(days=84)).isoformat()
    assert (row["on_hand"], row["resting"]) == ("20", "100")


def test_ac_p18_a_resting_lot_counts_toward_the_suggestion_only_when_ready_within_the_cover(db, demand_world, sales):
    """An 8-week target: horizon 8 x 7 + 2 = 58 days. 100 resting until day 21 count; the need
    is 10 x 58 / 7 - 120 < 0, so nothing is suggested. Resting until day 70 they don't count,
    and one batch is suggested."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    _selling_ten_a_week(db, org_id, output_id, sales)
    _rest(db, org_id, output_id, THREE_WEEKS)
    forecast_service.save_target(db, org_id, None, {"source_output_id": str(output_id), "weeks_of_cover": 8})
    _bottled(db, org_id, output_id, 20, -30)
    resting = _bottled(db, org_id, output_id, 100, 0)

    (row,) = sources._cover(db, org_id)["products"]
    assert row["suggestion"] is None

    resting.extra_data = {"ready_date_actual": {"date": _local_noon(70).isoformat()}}
    db.flush()
    (row,) = sources._cover(db, org_id)["products"]
    assert row["suggestion"]["batches"] == 1


def test_ac_p19_a_lot_with_no_ready_date_yet_is_not_counted_and_says_why(db, demand_world, sales):
    """The output's Ready Date is set at execution and none was recorded: the date is unknown.
    The lot isn't stock now or later, and the row says so; nothing is guessed."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    _selling_ten_a_week(db, org_id, output_id, sales)
    _rest(db, org_id, output_id, {"enabled": True, "mode": "set_at_execution"})
    _bottled(db, org_id, output_id, 100, -1)
    dated = _bottled(db, org_id, output_id, 30, -1)
    dated.extra_data = {"ready_date_actual": {"date": _local_noon(-1).isoformat()}}
    db.flush()

    (row,) = sources._cover(db, org_id)["products"]

    assert row["on_hand"] == "30"
    assert row["resting"] == "0"
    assert "100 bottles of Gin have no Ready Date yet, so they aren't counted" in row["unknowns"]


@pytest.mark.parametrize(("due_in_days", "planned"), [(7, True), (30, False)], ids=["due_sooner", "due_later"])
def test_ac_p20_netting_takes_a_resting_lot_only_from_its_ready_date(db, demand_world, due_in_days, planned):
    """100 bottles resting until day 21. An order for 100 due on day 7 can't be met from them,
    so a batch is planned; one due on day 30 is covered by them."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    lot = sources._stock(db, org_id, output_id, 100)
    lot.extra_data = {"ready_date_actual": {"date": _local_noon(21).isoformat()}}
    demand = sources._demand(db, org_id, output_id, 100, due_in_days)
    db.flush()

    rows, created = batch_service.plan_demand(db, org_id, demand.id, {}, today=TODAY)

    assert bool(rows) is planned and created is planned
    if planned:
        assert Decimal(rows[0].snapshot["covered_quantity"]) == 0


def test_ac_p21_a_promise_does_not_count_resting_stock_as_in_stock_now(db, demand_world):
    """100 ready now and 600 resting until day 21; 600 wanted. Not in stock now: two 250-bottle
    batches make the 500 short by day 2, sooner than the resting lot."""
    org_id, output_id, _ = sources._setup(db, demand_world)  # 250-bottle batches taking 2 days
    sources._stock(db, org_id, output_id, 100)
    resting = sources._stock(db, org_id, output_id, 600)
    resting.extra_data = {"ready_date_actual": {"date": _local_noon(21).isoformat()}}
    db.flush()

    result = promise.promise(db, org_id, {"source_output_id": str(output_id), "quantity": "600"}, today=TODAY)

    assert (result["from"], result["in_stock"]) == ("plan", 100.0)
    assert result["ready_date"] == (TODAY + timedelta(days=2)).isoformat()
    assert result["resting"] == 600.0
    assert result["availability_rule"] == stock.AVAILABILITY_RULE


def test_ac_p21_a_promise_waits_for_resting_stock_when_it_is_ready_sooner_than_a_batch(db, demand_world):
    """600 resting until tomorrow, 600 wanted: ready tomorrow from stock, before a 2-day batch."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    resting = sources._stock(db, org_id, output_id, 600)
    resting.extra_data = {"ready_date_actual": {"date": _local_noon(1).isoformat()}}
    db.flush()

    result = promise.promise(db, org_id, {"source_output_id": str(output_id), "quantity": "600"}, today=TODAY)

    assert (result["from"], result["in_stock"]) == ("stock", 0.0)
    assert result["ready_date"] == (TODAY + timedelta(days=1)).isoformat()
    assert result["reason"].startswith(f"Ready {promise._fmt(TODAY + timedelta(days=1))} from stock")


def test_ac_p19_a_lot_whose_producing_step_has_not_completed_has_no_ready_date(db, demand_world, sales):
    """A three-week wait counts from when bottling actually completed. A lot whose bottling step
    hasn't completed has no ready date to count from, so it isn't counted (not today, not later)."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    _selling_ten_a_week(db, org_id, output_id, sales)
    _rest(db, org_id, output_id, THREE_WEEKS)
    _bottled(db, org_id, output_id, 20, -30)
    sources._stock(db, org_id, output_id, 100)  # its execution step is still pending

    (row,) = sources._cover(db, org_id)["products"]

    assert (row["on_hand"], row["resting"], row["available"]) == ("20", "0", "20")
    assert "100 bottles of Gin have no Ready Date yet, so they aren't counted" in row["unknowns"]


def test_ac_p18_a_lot_that_expires_before_its_ready_date_never_counts(db, demand_world, sales):
    """Ready on day 21 but out of date on day 10: it can never be used, so it isn't supply."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    _selling_ten_a_week(db, org_id, output_id, sales)
    _rest(db, org_id, output_id, THREE_WEEKS)
    _bottled(db, org_id, output_id, 20, -30)
    lot = _bottled(db, org_id, output_id, 100, 0)
    lot.expiry_date = TODAY + timedelta(days=10)
    db.flush()

    (row,) = sources._cover(db, org_id)["products"]

    assert (row["on_hand"], row["resting"]) == ("20", "0")
