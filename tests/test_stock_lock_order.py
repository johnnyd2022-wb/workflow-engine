"""Everything that changes several batches locks them in one order, by id (WB STOCKTAKE-RETURN-STALE-LOT).

Two requests that lock the same two batches in opposite orders wait on each other until PostgreSQL ends one.
"""

# ruff: noqa: F811 -- re-exported pytest fixtures
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from uuid import UUID

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.stocktake import StocktakeLine
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.security.tenant_scope import unscoped
from app.features.inventory import stocktake
from tests.lock_order import HeldLotError, held_lots
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_excise import world  # noqa: F401
from tests.test_stocktake import MAIN, TODAY, _count, _line, _start, st  # noqa: F401

CAR = "Sam's car"


def _together(db, first, second):
    """Run both at once: ``first`` stops after its first batch lock until ``second`` waits on it."""
    locked, go_on = Event(), Event()

    def run(work, pause):
        with unscoped(), Session(db.get_bind()) as session:
            connection = session.connection()
            if pause:

                @event.listens_for(connection, "after_cursor_execute")
                def _pause(conn, cursor, statement, parameters, context, executemany):
                    looks = "SKIP LOCKED" in statement  # the guard's own (tests/lock_order.py), not the code's
                    if (
                        "FROM inventory_items" in statement
                        and "FOR UPDATE" in statement
                        and not (looks or locked.is_set())
                    ):
                        locked.pid = conn.connection.dbapi_connection.info.backend_pid
                        locked.set()
                        assert go_on.wait(20)

            work(session)
            session.commit()

    waiting = text("SELECT EXISTS (SELECT FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid)))")
    # Autocommit: inside one transaction PostgreSQL keeps showing the connections it had at the first look.
    watching = db.get_bind().engine.execution_options(isolation_level="AUTOCOMMIT")
    with ThreadPoolExecutor(max_workers=2) as pool, watching.connect() as watch:
        one = pool.submit(run, first, True)
        assert locked.wait(20) or one.result()
        two = pool.submit(run, second, False)
        for _ in range(1000):
            if two.done() or watch.scalar(waiting, {"pid": locked.pid}):
                break
            Event().wait(0.02)
        else:
            go_on.set()
            pytest.fail("the second request neither waited nor finished")
        go_on.set()
        one.result(timeout=20)
        two.result(timeout=20)


@pytest.fixture(params=["main first", "car first"])
def pair(st, request):
    """A batch with 10 at the main area and 3 in the car. Ids are random, so make batches until the order is right."""
    org, repo = st["org"], st["repo"]
    for number in range(60):
        lot = st["lot"](f"VAT{number}", 13)
        in_car, _ = repo.move_lot(org.id, lot.id, "3", st["car"].id, TODAY)
        if (lot.id < in_car.id) == (request.param == "main first"):
            return lot.supplier_batch_number, lot.id, in_car.id
    pytest.fail("no batch had its ids in that order")


def _left(st, *ids):
    st["db"].expire_all()
    return tuple(st["db"].get(InventoryItem, lot_id).quantity for lot_id in ids)


def _move(org_id, lot_id, quantity, place_id):
    return lambda session: InventoryRepository(session).move_lot(
        org_id, lot_id, quantity, place_id, TODAY, commit=False
    )


def _resolve(org_id, line_id, reason, quantity, **more):
    def work(session):
        line = session.get(StocktakeLine, line_id)
        stocktake.resolve_line(session, org_id, line, [{"reason": reason, "quantity": quantity, **more}], None, TODAY)

    return work


def _counted(st, batch, counted, place=MAIN):
    body = _count(st["client"], _start(st["client"]), {(place, batch): counted})
    return UUID(_line(body, batch, place)["id"])


@pytest.mark.parametrize("move_first", [True, False])
def test_a_return_and_a_move_from_the_same_place_both_happen(st, pair, move_first):
    batch, main, car = pair
    org_id, car_place = st["org"].id, st["car"].id
    line_id = _counted(st, batch, "11")
    work = [_move(org_id, car, "1", None), _resolve(org_id, line_id, "returned", "1", location_id=str(car_place))]
    _together(st["db"], *(work if move_first else reversed(work)))
    assert _left(st, main, car) == (12, 1)


@pytest.mark.parametrize("out_first", [True, False])
def test_moves_in_opposite_directions_both_happen(st, pair, out_first):
    _batch, main, car = pair
    org_id = st["org"].id
    work = [_move(org_id, main, "4", st["car"].id), _move(org_id, car, "1", None)]
    _together(st["db"], *(work if out_first else reversed(work)))
    assert _left(st, main, car) == (7, 6)


def test_a_move_and_stock_found_in_the_other_place_both_happen(st, pair):
    batch, main, car = pair
    org_id, car_place = st["org"].id, st["car"].id
    line_id = _counted(st, batch, "9")
    found = _resolve(org_id, line_id, "found_elsewhere", "1", location_id=str(car_place))
    _together(st["db"], _move(org_id, car, "2", None), found)
    assert _left(st, main, car) == (11, 2)


@pytest.mark.parametrize("sale_first", [True, False])
@pytest.mark.parametrize("from_car", [True, False])
def test_a_sale_over_both_batches_and_a_move_both_happen(st, pair, sale_first, from_car):
    _batch, main, car = pair
    org_id = st["org"].id
    output_id = st["db"].get(InventoryItem, main).source_output_id
    move = _move(org_id, car, "1", None) if from_car else _move(org_id, main, "1", st["car"].id)

    def sale(session):
        InventoryRepository(session).consume_final_product_fifo(org_id, output_id, "5", commit=False)

    before = sum(q for (q,) in st["db"].query(InventoryItem.quantity).filter_by(org_id=org_id))
    _together(st["db"], *([sale, move] if sale_first else [move, sale]))
    st["db"].expire_all()
    assert sum(q for (q,) in st["db"].query(InventoryItem.quantity).filter_by(org_id=org_id)) == before - 5


def test_a_return_waits_for_a_write_off_of_the_same_bottle_and_is_refused(st, pair):
    """The write-off place keeps a batch of its own, which counts as linked to both. The bottle missing from the car
    is written off first, so it can't also be the one that came back."""
    batch, main, car = pair
    org_id = st["org"].id
    first = _counted(st, batch, "9")
    with unscoped(), Session(st["db"].get_bind()) as session:
        _resolve(org_id, first, "unexplained_loss", "1")(session)
        session.commit()
    lost = _counted(st, batch, "2", CAR)
    back = _counted(st, batch, "10")
    with pytest.raises(ValueError, match="already explained"):
        _together(
            st["db"],
            _resolve(org_id, lost, "unexplained_loss", "1"),
            _resolve(org_id, back, "returned", "1", location_id=str(st["car"].id)),
        )
    assert _left(st, main, car) == (9, 2), "the car holds what was counted there"


def test_a_batch_that_reaches_the_destination_while_a_move_waits_is_added_to(st):
    """Nothing is in the car when the second move looks; the first one puts a batch there before it gets the lock."""
    db, org = st["db"], st["org"]
    lot = st["lot"]("VAT44", 13)
    move = _move(org.id, lot.id, "2", st["car"].id)
    _together(db, move, move)
    db.expire_all()
    (in_car,) = db.query(InventoryItem).filter_by(org_id=org.id, location_id=st["car"].id)
    assert (db.get(InventoryItem, lot.id).quantity, in_car.quantity) == (9, 4)


def test_a_sale_waiting_for_a_move_sees_the_batch_it_made(st):
    db, org = st["db"], st["org"]
    lot = st["lot"]("VAT44", 13)
    output_id = lot.source_output_id
    taken = []

    def sale(session):
        taken.extend(InventoryRepository(session).consume_final_product_fifo(org.id, output_id, "13", commit=False))

    _together(db, _move(org.id, lot.id, "3", st["car"].id), sale)
    assert sorted(Decimal(row["quantity_consumed"]) for row in taken) == [3, 10]


def test_waiting_for_a_batch_while_holding_another_is_refused_in_tests(st, pair):
    """The guard behind the rest (``tests/lock_order.py``): a batch locked first, by a check or an earlier step, is out
    of order. Locking the same ones again, or after a savepoint let them go, is not."""
    _batch, main, car = pair
    org_id = st["org"].id
    with unscoped(), Session(st["db"].get_bind()) as session:
        repo = InventoryRepository(session)
        repo.get_inventory_item_by_id_for_update(car, org_id)
        with pytest.raises(HeldLotError):
            repo.move_lot(org_id, car, "1", None, TODAY, commit=False)
        session.rollback()

        let_go = session.begin_nested()
        repo.get_inventory_item_by_id_for_update(car, org_id)
        let_go.rollback()
        repo.move_lot(org_id, car, "1", None, TODAY, commit=False)
        repo.move_lot(org_id, main, "1", st["car"].id, TODAY, commit=False)
        session.rollback()

        # A lock taken under a savepoint is kept once that is released, and so is one taken twice.
        for _again in range(2):
            with session.begin_nested():
                repo.get_inventory_item_by_id_for_update(car, org_id)
            assert held_lots(session, org_id) == {car}
        with Session(st["db"].get_bind()) as other:
            assert held_lots(other, org_id) == set()  # someone else's
        with pytest.raises(HeldLotError):
            repo.move_lot(org_id, main, "1", st["car"].id, TODAY, commit=False)
        session.rollback()


def test_two_changes_looking_at_once_are_not_taken_for_holding_a_batch(st):
    """Looking locks the free batches for a moment, so two looks could each find the other's."""
    org_id = st["org"].id
    for number in range(3):
        st["lot"](f"VAT{number}", 5)

    def look(_):
        with unscoped(), Session(st["db"].get_bind()) as session:
            return [held for held in (held_lots(session, org_id) for _ in range(150)) if held]

    with ThreadPoolExecutor(max_workers=3) as pool:
        assert list(pool.map(look, range(3))) == [[], [], []]
