"""Margins beside the closed months (design review X2, wb DR-X2A2).

An invoice dated October that reaches biz-e in November is an October sale in margins and November's stock in the
accounts. Neither figure moves to match the other: the report gives both and the gap.
"""

# ruff: noqa: F811 -- fixtures are re-exported and used as test arguments

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.costing import stock_value
from app.features.crm.services.sales_returns import record_return
from tests.costing_helpers import new_org, price, purge, user_client
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_costing_margins import API, _credit, world  # noqa: F401 -- fixture re-export

SEP, OCT, NOV = date(2026, 9, 30), date(2026, 10, 31), date(2026, 11, 30)
LINE = "Wildflower Gin 700ml"


def _month_end(db, org, last_day, *, close=True, kind="month_end"):
    """A snapshot labelled ``last_day`` holding everything recorded until now."""
    from app.core.utils.time import utc_now

    made = stock_value.take_snapshot(db, org.id, kind=kind, as_of_date=last_day, cutoff_at=utc_now())
    if close and made.status == stock_value.PROVISIONAL:
        stock_value.close_snapshot(db, org.id, made)
    db.commit()
    return made


def _sell(world, item, units, day, *, take=True):
    invoice = world["sell"]([(LINE, units, units * 40, units * 6)], day=day)
    if take:
        _take(world, invoice, item, units)
    return invoice


def _take(world, invoice, item, units):
    InventoryRepository(world["db"]).consume_final_product_lot(
        world["org"].id, item.id, Decimal(units), reference="sale"
    )
    world["allocate"](invoice, "l1", item, units)


def _report(world, start="2026-10", end="2026-11"):
    response = world["client"].get(f"{API}?from={start}&to={end}")
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def _closed(world, **months):
    return {
        m["month"]: (m["margins_cost"], m["closed_cost"], m["difference"])
        for m in _report(world, **months)["closed_months"]
    }


def test_an_invoice_that_arrives_late_shows_in_both_months(world, db):
    org = world["org"]
    gin = world["lot"]("B1", unit_cost=10)
    _month_end(db, org, SEP)
    _sell(world, gin, 5, date(2026, 10, 7))
    _month_end(db, org, OCT)
    assert _closed(world) == {"2026-10": ("50.00", "50.00", "0.00")}

    # Dated 30 October, recorded in November: October's margins grow and its closed cost doesn't.
    _sell(world, gin, 2, date(2026, 10, 30))
    _month_end(db, org, NOV)
    assert _closed(world) == {
        "2026-11": ("0.00", "20.00", "-20.00"),
        "2026-10": ("70.00", "50.00", "20.00"),
    }
    assert [m["month"] for m in _report(world)["closed_months"]] == ["2026-11", "2026-10"]
    assert list(_closed(world, start="2026-10", end="2026-10")) == ["2026-10"]


def test_a_cost_added_after_the_close_moves_only_the_margins(world, db):
    org = world["org"]
    gin = world["lot"]("B1", unit_cost=10)
    _month_end(db, org, SEP)
    _sell(world, gin, 5, date(2026, 10, 7))
    _month_end(db, org, OCT)
    price(db, org.id, gin.id, 1500, 100)  # the bill comes to $15 a bottle, not $10
    assert _closed(world)["2026-10"] == ("75.00", "50.00", "25.00")


def _sell_five_and_return_two(world, db, condition):
    """Five sold at $10 in October, two of them credited and back in ``condition``."""
    from app.features.crm.models.xero_credit_note import XeroCreditNote

    gin = world["lot"]("B1", unit_cost=10)
    _month_end(db, world["org"], SEP)
    invoice = _sell(world, gin, 5, date(2026, 10, 7))
    line = _credit(world, db)
    db.get(XeroCreditNote, line.credit_note_id).allocated_invoice_ids = [invoice.xero_invoice_id]
    returned = record_return(
        db,
        world["org"].id,
        None,
        condition=condition,
        quantity="2",
        received_on=date(2026, 10, 20),
        credit_note_line_id=line.id,
    )
    db.commit()
    return gin, returned


@pytest.mark.parametrize(
    ("condition", "margins_cost", "closed_cost", "difference"),
    [
        ("resaleable", "30.00", "30.00", "0.00"),
        ("damaged", "30.00", "50.00", "-20.00"),
        ("destroyed", "50.00", "50.00", "0.00"),
    ],
)
def test_which_returns_come_off_each_cost(world, db, condition, margins_cost, closed_cost, difference):
    """Margins take a return off the cost while it is still stock. The close takes it off the sales only when it
    rejoined its batch: damaged goods are a lot of their own, which it counts as stock added. Destroyed goods
    are gone, so they stay in both (wb COGS-DESTROYED-RETURNS)."""
    org = world["org"]
    gin, returned = _sell_five_and_return_two(world, db, condition)
    assert (returned.resulting_lot_id == gin.id) is (condition == "resaleable")
    october = _month_end(db, org, OCT)
    assert _closed(world)["2026-10"] == (margins_cost, closed_cost, difference)
    added = {
        m.inventory_item_id
        for m in db.query(stock_value.StockValueMovement).filter_by(snapshot_id=october.id, kind="added_other")
    }
    assert (returned.resulting_lot_id in added) is (condition != "resaleable")


def test_a_destroyed_return_is_one_loss_in_the_close(world, db):
    """The write-off is the same two bottles as the sale's cost. The close adds the returned lot at the last known
    price and wastes it at once, so the month loses $50 of stock, never $70."""
    org = world["org"]
    _gin, returned = _sell_five_and_return_two(world, db, "destroyed")
    october = _month_end(db, org, OCT)
    moves = db.query(stock_value.StockValueMovement).filter_by(snapshot_id=october.id).all()
    of_return = {m.kind: Decimal(str(m.value)) for m in moves if m.inventory_item_id == returned.resulting_lot_id}
    assert of_return == {"added_other": 20, "wastage": -20}
    assert sum(Decimal(str(m.value)) for m in moves) == -50
    assert _closed(world)["2026-10"] == ("50.00", "50.00", "0.00")


def test_only_a_month_closed_at_both_ends_is_compared(world, db):
    org = world["org"]
    gin = world["lot"]("B1", unit_cost=10)
    first = _month_end(db, org, SEP, close=False)
    _sell(world, gin, 5, date(2026, 10, 7))
    october = _month_end(db, org, OCT, close=False)
    assert _closed(world, start="2026-09", end="2026-11") == {}, "nothing is closed yet"
    stock_value.close_snapshot(db, org.id, first)
    db.commit()
    assert _closed(world, start="2026-09", end="2026-11") == {}, "September has no month before it"
    stock_value.close_snapshot(db, org.id, october)
    db.commit()
    assert list(_closed(world, start="2026-09", end="2026-11")) == ["2026-10"]


def test_a_snapshot_taken_by_hand_mid_month_doesnt_lose_its_sales(world, db):
    org = world["org"]
    gin = world["lot"]("B1", unit_cost=10)
    _month_end(db, org, SEP)
    _sell(world, gin, 3, date(2026, 10, 7))
    _month_end(db, org, date(2026, 10, 15), kind="manual")
    _sell(world, gin, 2, date(2026, 10, 20))
    _month_end(db, org, OCT)
    assert _closed(world) == {"2026-10": ("50.00", "50.00", "0.00")}


def test_stock_with_no_cost_is_said_not_shown_as_a_true_zero(world, db):
    org = world["org"]
    unpriced = world["lot"]("B1")
    _month_end(db, org, SEP)
    _sell(world, unpriced, 5, date(2026, 10, 7))
    _month_end(db, org, OCT)
    (october,) = _report(world)["closed_months"]
    assert (october["margins_cost"], october["difference"], october["missing_costs"]) == (None, None, True)


def test_another_organisations_closed_months_never_show(world, db, flask_app):
    org = world["org"]
    gin = world["lot"]("B1", unit_cost=10)
    _month_end(db, org, SEP)
    _sell(world, gin, 5, date(2026, 10, 7))
    _month_end(db, org, OCT)
    other = new_org(db)
    try:
        from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository

        FeatureSubscriptionRepository(db).grant(other.id, "crm")
        db.commit()
        body = user_client(db, flask_app, other).get(f"{API}?from=2026-10&to=2026-11").get_json()
        assert body["closed_months"] == []
    finally:
        purge(db, other)


def test_reading_margins_changes_no_snapshot(world, db):
    from app.features.costing.models import StockValueSnapshot

    org = world["org"]
    world["lot"]("B1", unit_cost=10)
    _month_end(db, org, SEP, close=False)
    _report(world, "2026-09")
    db.expire_all()
    assert [s.status for s in db.query(StockValueSnapshot).filter_by(org_id=org.id)] == ["provisional"]
