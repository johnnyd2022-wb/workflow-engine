"""Production planning contract (spec .agents/specs/production-planning.md, design review P5).

Worked examples for the stock-cover rules the spec states and no other test pinned: which lots
count as stock on hand (X3: the planner's own rule, P4 reviewed links; hold flags; inputs recorded on
an unfinished step), what counts as ordered, a product with no sales in the window, and the lower
clamp on the seasonal factor.
"""

import json
from datetime import date, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import text

from app.core.db.models.execution_step import ExecutionStep
from app.core.db.repositories.execution_repo import ExecutionRepository
from app.features.planning import forecast_service, lot_links
from app.features.planning.request_payloads import PlanningLotInput
from tests.features.planning import test_demand_sources as sources

flask_app = sources.flask_app
base_demand_world = sources.base_demand_world
demand_world = sources.demand_world
sales = sources.sales

TODAY = sources.TODAY


def test_ac_p8_on_hand_counts_only_usable_lots_made_as_that_output(db, demand_world, sales):
    """30 made as the output count. A same-named lot with no output id (bought in, imported or
    legacy: design review P4), an expired lot and a lot flagged on hold add nothing."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    sources._mapping(db, org_id, output_id)
    sales({org_id: [sources._sale(7 * k + 1, 10) for k in range(12)]}, {org_id: TODAY - timedelta(days=90)})
    sources._stock(db, org_id, output_id, 30)
    legacy = sources._stock(db, org_id, output_id, 500)
    legacy.source_output_id = None
    sources._stock(db, org_id, output_id, 400, expiry_date=TODAY - timedelta(days=1))
    sources._stock(db, org_id, output_id, 300, extra_data={"on_hold": True})
    db.flush()

    (row,) = sources._cover(db, org_id)["products"]

    assert row["on_hand"] == "30"
    assert row["runs_out_on"] == (TODAY + timedelta(days=21)).isoformat()  # 30 at 10 a week

    # A deliberate, revocable link counts the same lot without inventing its provenance.
    assert lot_links.set_link(
        db, org_id, legacy.id, PlanningLotInput(source_output_id=output_id, expected_output_id=None)
    )
    assert sources._cover(db, org_id)["products"][0]["on_hand"] == "530"
    assert legacy.source_output_id is None
    assert lot_links.set_link(
        db, org_id, legacy.id, PlanningLotInput(source_output_id=None, expected_output_id=output_id)
    )
    assert sources._cover(db, org_id)["products"][0]["on_hand"] == "30"


def test_ac_p5_no_sales_in_the_window_is_a_zero_rate_with_no_run_out_date(db, demand_world, sales):
    """Sold 100 days ago, outside a 12-week window: the rate is 0, so with stock there is no
    run-out date, and with none it has run out today."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    sources._mapping(db, org_id, output_id)
    sales({org_id: [sources._sale(100, 40)]}, {org_id: TODAY - timedelta(days=100)})
    lot = sources._stock(db, org_id, output_id, 30)

    (row,) = sources._cover(db, org_id)["products"]
    assert (row["weekly_rate"], row["runs_out_on"]) == ("0", None)
    assert row["summary"] == "No sales in the last 12 weeks."

    lot.expiry_date = TODAY - timedelta(days=1)  # nothing usable left
    db.flush()
    (row,) = sources._cover(db, org_id)["products"]
    assert row["runs_out_on"] == TODAY.isoformat()


def test_ac_p3_the_seasonal_factor_is_clamped_to_a_quarter():
    """Last year the coming 12 weeks sold 10 a week against 100 a week before them: x0.1, held at
    x0.25. Trailing 40 a week becomes 10 a week, and the note gives the factor used."""
    today = date(2026, 12, 31)

    def week(weeks_ago, units):
        return (today - timedelta(weeks=weeks_ago) + timedelta(days=3), Decimal(units))

    sold = [week(k, 40) for k in range(1, 13)]
    sold += [week(k, 10) for k in range(41, 53)]  # last year's next 12 weeks
    sold += [week(k, 100) for k in range(53, 65)]  # last year's same trailing 12 weeks
    rate, factor, note = forecast_service.weekly_rate(sold, today=today, weeks=12, has_year=True)[:3]

    assert (factor, rate) == (Decimal("0.25"), Decimal("10"))
    assert note == "Last year the next 12 weeks sold 25% of the 12 weeks before them"


@pytest.mark.parametrize(
    "extra",
    [{"quarantined": True}, {"in_transit": True}, ["not", "a", "dict"], {"contract_customer_id": "someone"}],
    ids=["quarantined", "in_transit", "non_dict", "contract_marker"],
)
def test_ac_p8_hold_flags_in_a_lots_json_keep_it_out_of_stock(db, demand_world, sales, extra):
    org_id, output_id, _ = sources._setup(db, demand_world)
    sources._mapping(db, org_id, output_id)
    sales({org_id: [sources._sale(7 * k + 1, 10) for k in range(12)]}, {org_id: TODAY - timedelta(days=90)})
    sources._stock(db, org_id, output_id, 30)
    flagged = sources._stock(db, org_id, output_id, 300)
    # Written as legacy rows were, past the ORM: the stock guard refuses a new contract marker.
    db.execute(
        text("UPDATE inventory_items SET extra_data = CAST(:extra AS jsonb) WHERE id = :id"),
        {"extra": json.dumps(extra), "id": flagged.id},
    )
    db.expire(flagged)

    (row,) = sources._cover(db, org_id)["products"]

    assert row["on_hand"] == "30"


def test_ac_p8_an_input_recorded_on_an_unfinished_step_comes_off_on_hand(db, demand_world, sales):
    """30 on hand, 12 of them recorded as an input on a step still in progress: 18 count."""
    org_id, output_id, step = sources._setup(db, demand_world)
    sources._mapping(db, org_id, output_id)
    sales({org_id: [sources._sale(7 * k + 1, 10) for k in range(12)]}, {org_id: TODAY - timedelta(days=90)})
    lot = sources._stock(db, org_id, output_id, 30)
    execution = ExecutionRepository(db).create_execution(org_id, step.process_id, commit=False)
    pending = (
        db.query(ExecutionStep)
        .filter(ExecutionStep.org_id == org_id, ExecutionStep.execution_id == execution.id)
        .first()
    )
    pending.actual_inputs = [{"inventory_item_id": str(lot.id), "quantity": "12", "unit": "bottles"}]
    db.flush()

    (row,) = sources._cover(db, org_id)["products"]

    assert row["on_hand"] == "18"


def test_ac_p7_a_contract_order_is_not_in_the_producers_ordered(db, demand_world, sales):
    """A contract customer's order is met from that customer's stock, so it doesn't come off the
    producer's available stock; an open manual order does."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    sources._mapping(db, org_id, output_id)
    sales({org_id: [sources._sale(7 * k + 1, 10) for k in range(12)]}, {org_id: TODAY - timedelta(days=90)})
    sources._stock(db, org_id, output_id, 100)
    sources._contract(db, org_id, output_id, 600)
    sources.contract_sync.sync_contract_demand(db, org_id)
    sources._demand(db, org_id, output_id, 40, 10)

    (row,) = sources._cover(db, org_id)["products"]

    assert (row["ordered"], row["available"]) == ("40", "60")


def test_ac_p7_a_manual_order_comes_off_every_sites_cover(db, demand_world, sales):
    """A demand carries no site, so one open manual order of 40 is in each site's `ordered`:
    500 at the main site leaves 460, 30 at the cellar door leaves -10 (spec known gap "Orders
    have no site"). A fix that scopes orders to a site has to change this test on purpose."""
    org_id, output_id, _ = sources._setup(db, demand_world)
    main, cellar = sources._two_sites(db, org_id)
    sources._mapping(db, org_id, output_id)
    sales({org_id: [sources._sale(7 * k + 1, 10) for k in range(12)]}, {org_id: TODAY - timedelta(days=90)})
    sources._stock(db, org_id, output_id, 500, site_id=main.id)
    sources._stock(db, org_id, output_id, 30, site_id=cellar.id)
    sources._demand(db, org_id, output_id, 40, 10)

    def row(site):
        (product,) = forecast_service.cover(db, org_id, site, today=TODAY, weeks=12)["products"]
        return product["ordered"], product["available"]

    assert row(main) == ("40", "460")
    assert row(cellar) == ("40", "-10")
