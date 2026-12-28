"""A difference is explained once, however many counts found it (WB STOCKTAKE-TWO-OPEN-COUNTS).

A line whose stock was corrected after it was counted has to be counted again before it can be resolved.
Sales, production and moves after the count leave it as it was: the difference stands beside them. Wastage is
asked about (tests/test_stocktake_wastage_since_count.py).
"""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date
from itertools import product
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.backend.event_writer import EventWriter
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.stock_location import StockLocation
from app.core.db.models.stocktake import StocktakeLine, StocktakeResolution
from app.core.security.tenant_scope import unscoped
from app.features.inventory import stocktake
from tests.costing_helpers import complete, workflow
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_excise import world  # noqa: F401
from tests.test_stocktake import MAIN, TODAY, _count, _line, _start, st  # noqa: F401

CAR = "Sam's car"
AGAIN = "was corrected after you counted it"


def _resolve(client, body, batch, reason, quantity, place=MAIN, **more):
    url = f"/api/core/stocktakes/{body['id']}/lines/{_line(body, batch, place)['id']}/resolve"
    return client.post(url, json={"reasons": [{"reason": reason, "quantity": quantity, **more}]})


def _short_by_3(st):
    """VAT44: 50 on hand, 47 counted in a stocktake that is still open."""
    lot = st["lot"]("VAT44", 50)
    return lot, _count(st["client"], _start(st["client"]), {(MAIN, "VAT44"): "47"})


def _left(st, lot):
    st["db"].expire_all()
    st["db"].refresh(lot)
    return lot.quantity


def _refused(answer):
    assert answer.status_code == 400 and AGAIN in answer.get_json()["error"], answer.get_json()


def test_two_open_stocktakes_write_off_a_shortage_once(st):
    lot, one = _short_by_3(st)
    client = st["client"]
    st["lot"]("VAT45", 20)
    two = _count(client, _start(client), {(MAIN, "VAT44"): "47", (MAIN, "VAT45"): "18"})
    assert _resolve(client, one, "VAT44", "unexplained_loss", "3").status_code == 200
    second = _resolve(client, two, "VAT44", "unexplained_loss", "3")
    _refused(second)
    assert "It holds 47 bottles now. Count it again first" in second.get_json()["error"]
    assert _left(st, lot) == 47
    # The rest of that count is untouched, and counting this line again settles it.
    two = client.get(f"/api/core/stocktakes/{two['id']}").get_json()
    assert (_line(two, "VAT44")["status"], _line(two, "VAT45")["counted"]) == ("open", "18")
    assert _resolve(client, two, "VAT45", "broken", "2").status_code == 200
    two = _count(client, two, {(MAIN, "VAT44"): "47"})
    assert _line(two, "VAT44")["status"] == "matched"


def test_a_line_counted_again_can_be_resolved_for_what_is_still_missing(st):
    lot, one = _short_by_3(st)
    client = st["client"]
    two = _count(client, _start(client), {(MAIN, "VAT44"): "47"})
    assert _resolve(client, one, "VAT44", "unexplained_loss", "3").status_code == 200
    two = _count(client, two, {(MAIN, "VAT44"): "46"})
    assert _resolve(client, two, "VAT44", "unexplained_loss", "1").status_code == 200
    assert _left(st, lot) == 46


def test_bottles_found_in_another_place_are_moved_once(st):
    lot, client = st["lot"]("VAT44", 13), st["client"]
    in_car, _ = st["repo"].move_lot(st["org"].id, lot.id, "3", st["car"].id, TODAY)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "11", (CAR, "VAT44"): "2"})
    back = _resolve(client, body, "VAT44", "returned", "1", location_id=str(st["car"].id))
    assert back.status_code == 200, back.get_json()
    _refused(_resolve(client, body, "VAT44", "unexplained_loss", "1", CAR))
    assert (_left(st, lot), _left(st, in_car)) == (11, 2)


def test_bottles_found_elsewhere_are_not_brought_back_from_there_too(st):
    lot, client = st["lot"]("VAT44", 13), st["client"]
    in_car, _ = st["repo"].move_lot(st["org"].id, lot.id, "3", st["car"].id, TODAY)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "9", (CAR, "VAT44"): "4"})
    found = _resolve(client, body, "VAT44", "found_elsewhere", "1", location_id=str(st["car"].id))
    assert found.status_code == 200, found.get_json()
    _refused(_resolve(client, body, "VAT44", "unexplained_gain", "1", CAR))
    assert (_left(st, lot), _left(st, in_car)) == (9, 4)


def _typed(send, url, body):
    answer = send(url, json={**body, "quantity_seen": "50", "unit_seen": "bottles"})
    assert answer.status_code == 200, answer.get_json()


def _adjust(st, lot):
    _typed(st["client"].post, f"/api/core/inventory/{lot.id}/adjust", {"new_quantity": "47"})


def _edit(st, lot):
    body = {"name": lot.name, "unit": lot.unit, "inventory_type": "final_product", "quantity": "47"}
    _typed(st["client"].put, f"/api/core/inventory/{lot.id}", body)


@pytest.mark.parametrize("correct", [_adjust, _edit])
def test_a_quantity_typed_in_by_hand_asks_for_a_recount(st, correct):
    lot, body = _short_by_3(st)
    correct(st, lot)
    assert _left(st, lot) == 47
    _refused(_resolve(st["client"], body, "VAT44", "unexplained_loss", "3"))
    assert _left(st, lot) == 47


@pytest.mark.parametrize("reason", ["broken", "removed_unrecorded", "unexplained_loss"])
def test_every_way_to_explain_a_shortage_counts(st, reason):
    lot, one = _short_by_3(st)
    client = st["client"]
    two = _count(client, _start(client), {(MAIN, "VAT44"): "47"})
    assert _resolve(client, one, "VAT44", reason, "3").status_code == 200
    _refused(_resolve(client, two, "VAT44", "broken", "3"))
    assert _left(st, lot) == 47


@pytest.mark.parametrize("reason", ["under_recorded", "removal_not_happened", "unexplained_gain"])
def test_every_way_to_explain_a_surplus_counts(st, reason):
    lot, client = st["lot"]("VAT44", 50), st["client"]
    one, two = (_count(client, _start(client), {(MAIN, "VAT44"): "52"}) for _ in range(2))
    assert _resolve(client, one, "VAT44", reason, "2").status_code == 200
    _refused(_resolve(client, two, "VAT44", reason, "2"))
    assert _left(st, lot) == 52


# --- the same bottles in two places ------------------------------------------------------------------


def test_a_shortage_written_off_is_not_also_what_came_back_from_there(st):
    """STOCKTAKE-RETURN-AFTER-LOSS: main has 1 more and the car 1 fewer. The car's was written off first."""
    lot, client = st["lot"]("VAT44", 13), st["client"]
    in_car, _ = st["repo"].move_lot(st["org"].id, lot.id, "3", st["car"].id, TODAY)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "11", (CAR, "VAT44"): "2"})
    assert _resolve(client, body, "VAT44", "unexplained_loss", "1", CAR).status_code == 200
    for _again in range(2):  # counting this line again doesn't make it all right
        back = _resolve(client, body, "VAT44", "returned", "1", location_id=str(st["car"].id))
        assert back.status_code == 400
        assert back.get_json()["error"] == (
            f"The difference in {lot.name} at Sam's car is already explained in a stocktake that's still open, so it "
            "can't be this stock as well. Choose another reason"
        )
        assert (_left(st, lot), _left(st, in_car)) == (10, 2)
        body = _count(client, body, {(MAIN, "VAT44"): "11"})
    assert _resolve(client, body, "VAT44", "removal_not_happened", "1").status_code == 200
    assert (_left(st, lot), _left(st, in_car)) == (11, 2)


def _partly_explained(st):
    """The books say 10 here and 3 in the car. 11 and 1 were counted. Of the 2 missing from the car, 1 was broken."""
    lot, client = st["lot"]("VAT44", 13), st["client"]
    in_car, _ = st["repo"].move_lot(st["org"].id, lot.id, "3", st["car"].id, TODAY)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "11", (CAR, "VAT44"): "1"})
    parts = [{"reason": "broken", "quantity": "1"}, {"reason": "investigating", "quantity": "1"}]
    url = f"/api/core/stocktakes/{body['id']}/lines/{_line(body, 'VAT44', CAR)['id']}/resolve"
    assert client.post(url, json={"reasons": parts}).status_code == 200
    return lot, in_car, body


@pytest.mark.parametrize("car_again", [True, False])
def test_the_rest_of_a_partly_explained_shortage_can_be_what_came_back(st, car_again):
    lot, in_car, body = _partly_explained(st)
    client, car = st["client"], str(st["car"].id)
    body = _count(client, body, {(MAIN, "VAT44"): "11", **({(CAR, "VAT44"): "1"} if car_again else {})})
    back = _resolve(client, body, "VAT44", "returned", "1", location_id=car)
    assert back.status_code == 200, back.get_json()
    assert (_left(st, lot), _left(st, in_car)) == (11, 1)
    body = _count(client, body, {(CAR, "VAT44"): "1"})
    assert _line(body, "VAT44", CAR)["status"] == "matched"


def test_a_shortage_explained_in_two_parts_is_not_also_what_came_back(st):
    """The recount finds the car's other bottle, so nothing is missing there any more."""
    lot, in_car, body = _partly_explained(st)
    body = _count(st["client"], body, {(MAIN, "VAT44"): "11", (CAR, "VAT44"): "2"})
    back = _resolve(st["client"], body, "VAT44", "returned", "1", location_id=str(st["car"].id))
    assert back.status_code == 400 and "already explained" in back.get_json()["error"]
    assert (_left(st, lot), _left(st, in_car)) == (10, 2)


def test_no_more_comes_back_than_is_still_missing_there(st):
    lot, in_car, body = _partly_explained(st)
    body = _count(st["client"], body, {(MAIN, "VAT44"): "12", (CAR, "VAT44"): "1"})
    back = _resolve(st["client"], body, "VAT44", "returned", "2", location_id=str(st["car"].id))
    assert back.status_code == 400 and "already explained" in back.get_json()["error"]
    assert (_left(st, lot), _left(st, in_car)) == (10, 2)


@pytest.mark.parametrize("numbered", [True, False])
@pytest.mark.parametrize("short_last", [True, False])
@pytest.mark.parametrize("last_has_higher_id", [True, False])
def test_the_last_count_of_a_place_decides_even_with_no_stock_event_between(
    st, last_has_higher_id, short_last, numbered
):
    """Codex on !1063: the car was counted 1, then 2, in two stocktakes. The one with the higher id was taken as last."""
    lot, in_car, one = _partly_explained(st)
    client, db = st["client"], st["db"]
    two = _start(client)
    lines = {body["id"]: _line(body, "VAT44", CAR)["id"] for body in (one, two)}
    first, last = sorted((one, two), key=lambda body: lines[body["id"]], reverse=not last_has_higher_id)
    first = _count(client, first, {(CAR, "VAT44"): "2" if short_last else "1"})
    last = _count(client, last, {(CAR, "VAT44"): "1" if short_last else "2", (MAIN, "VAT44"): "11"})
    seqs = {db.get(StocktakeLine, UUID(line)).counted_after_seq for line in lines.values()}
    assert len(seqs) == 1
    if not numbered:  # both counted before this version
        db.query(StocktakeLine).filter(StocktakeLine.id.in_(lines.values())).update({"count_number": 0})
        db.commit()
    back = _resolve(client, last, "VAT44", "returned", "1", location_id=str(st["car"].id))
    if numbered and short_last:
        assert back.status_code == 200, back.get_json()
        assert (_left(st, lot), _left(st, in_car)) == (11, 1)
        return
    why = "already explained" if numbered else "nothing says which count came last. Count it again there first"
    assert back.status_code == 400 and why in back.get_json()["error"], back.get_json()
    assert (_left(st, lot), _left(st, in_car)) == (10, 2)


def test_what_is_still_missing_comes_back_to_one_place_only(st):
    """Two places have 1 too many, and the car is 1 short. The car's bottle can only be one of them."""
    van = StockLocation(org_id=st["org"].id, name="Van", inside_licensed_area=False)
    st["db"].add(van)
    st["db"].commit()
    lot, in_car, body = _partly_explained(st)
    in_van, _ = st["repo"].move_lot(st["org"].id, lot.id, "3", van.id, TODAY)
    client, car = st["client"], str(st["car"].id)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "8", (CAR, "VAT44"): "1", ("Van", "VAT44"): "4"})
    assert _resolve(client, body, "VAT44", "returned", "1", location_id=car).status_code == 200
    body = _count(client, body, {("Van", "VAT44"): "4"})
    again = _resolve(client, body, "VAT44", "returned", "1", "Van", location_id=car)
    assert again.status_code == 400 and "Count it again there first" in again.get_json()["error"]
    assert [_left(st, held) for held in (lot, in_car, in_van)] == [8, 1, 3]


def test_a_finished_stocktake_can_be_counted_again_until_its_difference_is_settled(st):
    """A was finished with 3 under investigation. They were counted again, then another stocktake wrote them off."""
    lot, one = _short_by_3(st)
    client = st["client"]
    assert _resolve(client, one, "VAT44", "investigating", "3").status_code == 200
    assert client.post(f"/api/core/stocktakes/{one['id']}/complete").status_code == 200
    two = _count(client, _start(client), {(MAIN, "VAT44"): "47"})
    one = _count(client, one, {(MAIN, "VAT44"): "47"})
    assert (one["status"], _line(one, "VAT44")["status"]) == ("done", "open")
    assert _resolve(client, two, "VAT44", "unexplained_loss", "3").status_code == 200
    _refused(_resolve(client, one, "VAT44", "unexplained_loss", "3"))
    _refused(_resolve(client, one, "VAT44", "investigating", "3"))
    one = _count(client, one, {(MAIN, "VAT44"): "47"})
    assert (one["status"], _line(one, "VAT44")["status"]) == ("done", "matched")
    assert _left(st, lot) == 47
    settled = client.put(f"/api/core/stocktakes/{one['id']}/lines/{_line(one, 'VAT44')['id']}", json={"counted": "46"})
    assert settled.status_code == 409 and settled.get_json()["error"] == "This stocktake is finished"


def test_stock_corrected_in_another_place_since_this_was_counted_is_not_moved_from_there(st):
    lot, client = st["lot"]("VAT44", 13), st["client"]
    in_car, _ = st["repo"].move_lot(st["org"].id, lot.id, "3", st["car"].id, TODAY)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "11"})
    st["repo"].set_inventory_item_quantity(in_car.id, st["org"].id, "2")
    back = _resolve(client, body, "VAT44", "returned", "1", location_id=str(st["car"].id))
    assert back.status_code == 400 and "at Sam's car was corrected after you counted this" in back.get_json()["error"]
    assert (_left(st, lot), _left(st, in_car)) == (10, 2)


SHORT, OVER = ("unexplained_loss", "broken", "found_elsewhere"), ("returned", "unexplained_gain")


@pytest.mark.parametrize(("in_car", "in_van"), list(product((2, 4), repeat=2)))
@pytest.mark.parametrize("car_first", [True, False])
def test_whatever_order_two_places_are_explained_in_each_ends_at_its_count(st, in_car, in_van, car_first):
    """The books say 3 in each. Every pair of answers, one after the other. An answer that is refused changes nothing;
    then the line is counted again and given an answer that is allowed. Neither place may end anywhere but its count."""
    db, org, client = st["db"], st["org"], st["client"]
    van = StockLocation(org_id=org.id, name="Van", inside_licensed_area=False)
    db.add(van)
    db.commit()
    places = {CAR: (st["car"].id, in_car), "Van": (van.id, in_van)}
    order = [CAR, "Van"] if car_first else ["Van", CAR]
    answers = [SHORT if places[place][1] < 3 else OVER for place in order]
    for number, pair in enumerate(product(*answers)):
        batch = f"VAT{number}"
        lot = st["lot"](batch, 20)
        car, _ = st["repo"].move_lot(org.id, lot.id, "6", st["car"].id, TODAY)
        lots = {CAR: car, "Van": st["repo"].move_lot(org.id, car.id, "3", van.id, TODAY)[0]}
        body = _count(client, _start(client), {(place, batch): str(count) for place, (_, count) in places.items()})
        for place, answer in zip(order, pair, strict=True):
            other = next(where for name, (where, _) in places.items() if name != place)
            tries = 0
            while _line(body, batch, place)["status"] == "open":
                tries += 1
                quantity = _line(body, batch, place)["variance"]
                plain = "unexplained_loss" if quantity.startswith("-") else "unexplained_gain"
                reason = answer if tries < 3 and answer in (SHORT if quantity.startswith("-") else OVER) else plain
                before = [_left(st, held) for held in lots.values()]
                more = {"location_id": str(other)} if reason in ("found_elsewhere", "returned") else {}
                done = _resolve(client, body, batch, reason, quantity.lstrip("-"), place, **more)
                if done.status_code == 200:
                    body = done.get_json()
                    continue
                assert tries < 4 and "explained" in done.get_json()["error"], (pair, done.get_json())
                assert [_left(st, held) for held in lots.values()] == before, pair
                body = _count(client, body, {(place, batch): str(places[place][1])})
        assert {place: _left(st, held) for place, held in lots.items()} == {CAR: in_car, "Van": in_van}, pair


# --- a correction saved by the version before this one, while it is being replaced --------------------


def _as_the_old_version_wrote_it(st):
    for event in (
        st["db"].query(EntityEvent).filter_by(org_id=st["org"].id, event_type="inventory_item.quantity_adjusted")
    ):
        event.payload = {key: value for key, value in event.payload.items() if key != "transfer_id"}
    st["db"].commit()


def test_a_write_off_by_the_old_version_after_the_count_asks_for_a_recount(st):
    lot, one = _short_by_3(st)
    client = st["client"]
    two = _count(client, _start(client), {(MAIN, "VAT44"): "47"})
    assert _resolve(client, one, "VAT44", "unexplained_loss", "3").status_code == 200
    _as_the_old_version_wrote_it(st)
    _refused(_resolve(client, two, "VAT44", "unexplained_loss", "3"))
    assert _left(st, lot) == 47
    assert _line(_count(client, two, {(MAIN, "VAT44"): "47"}), "VAT44")["status"] == "matched"


def test_stock_the_old_version_brought_in_after_the_count_asks_for_a_recount(st):
    lot, client = st["lot"]("VAT44", 13), st["client"]
    in_car, _ = st["repo"].move_lot(st["org"].id, lot.id, "3", st["car"].id, TODAY)
    one, two = (_count(client, _start(client), {(MAIN, "VAT44"): "11"}) for _ in range(2))
    back = _resolve(client, one, "VAT44", "returned", "1", location_id=str(st["car"].id))
    assert back.status_code == 200, back.get_json()
    _as_the_old_version_wrote_it(st)
    _refused(_resolve(client, two, "VAT44", "unexplained_gain", "1"))
    assert (_left(st, lot), _left(st, in_car)) == (11, 2)


# --- what doesn't ask for a recount ---------------------------------------------------------------


def _sale(st, lot):
    st["repo"].consume_final_product_lot(st["org"].id, lot.id, "5")


def _sale_undone(st, lot):
    st["repo"].reverse_final_product_fifo_consumption(st["org"].id, lot.id, "5")


def _production(st, lot):
    execution, (step,) = workflow(st["db"], st["org"].id, [[{"name": "Gift box", "unit": "units"}]])
    made = {"name": "Gift box", "quantity": 5, "unit": "units"}
    complete(st["client"], execution, step, [(lot, 5, "bottles")], [made])


def _move_out(st, lot):
    st["repo"].move_lot(st["org"].id, lot.id, "5", st["car"].id, TODAY)


def _investigated(st, lot):
    client = st["client"]
    other = _count(client, _start(client), {(MAIN, "VAT44"): "47"})
    assert _resolve(client, other, "VAT44", "investigating", "3").status_code == 200


def _renamed(st, lot):
    EventWriter(st["db"], st["org"].id).emit(
        event_type="inventory_item.updated",
        entity_type="inventory_item",
        entity_id=lot.id,
        payload={"reason": "manual_edit"},
        diff={"supplier": {"before": None, "after": "New"}},
    )
    st["db"].commit()


@pytest.mark.parametrize(
    ("change", "left"),
    [
        (_sale, 42),
        (_sale_undone, 52),
        (_production, 42),
        (_move_out, 42),
        (_investigated, 47),
        (_renamed, 47),
    ],
)
def test_an_ordinary_change_after_the_count_leaves_the_difference_to_resolve(st, change, left):
    lot, body = _short_by_3(st)
    change(st, lot)
    done = _resolve(st["client"], body, "VAT44", "unexplained_loss", "3")
    assert done.status_code == 200, done.get_json()
    assert _left(st, lot) == left


def test_an_ordinary_move_into_the_counted_lot_leaves_the_difference_to_resolve(st):
    lot, client, repo = st["lot"]("VAT44", 50), st["client"], st["repo"]
    in_car, _ = repo.move_lot(st["org"].id, lot.id, "5", st["car"].id, TODAY)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "42"})
    repo.move_lot(st["org"].id, in_car.id, "5", None, TODAY)
    assert _left(st, lot) == 50
    assert _resolve(client, body, "VAT44", "unexplained_loss", "3").status_code == 200
    assert _left(st, lot) == 47


def test_a_correction_of_another_batch_leaves_the_difference_to_resolve(st):
    lot, client = st["lot"]("VAT44", 50), st["client"]
    st["lot"]("VAT45", 20)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "47", (MAIN, "VAT45"): "18"})
    assert _resolve(client, body, "VAT45", "unexplained_loss", "2").status_code == 200
    assert _resolve(client, body, "VAT44", "unexplained_loss", "3").status_code == 200
    assert _left(st, lot) == 47


# --- order ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("busy", [False, True])
def test_a_correction_that_began_before_the_count_and_finished_after_it_counts(st, busy):
    """Its transaction, and so its now(), is older than the count. With ``busy`` it also
    already holds the business's place in the event order when the count is made."""
    lot, one = _short_by_3(st)
    db, org, client = st["db"], st["org"], st["client"]
    other = st["lot"]("VAT45", 20)
    two = _start(client)
    ids = org.id, _line(one, "VAT44")["id"], other.id
    with unscoped(), Session(db.get_bind()) as first:
        began = first.scalar(text("SELECT now()"))
        line = first.get(StocktakeLine, ids[1])
        if busy:
            EventWriter(first, ids[0]).emit(
                "inventory_item.updated", "inventory_item", ids[2], {"reason": "manual_edit"}
            )
        two = _count(client, two, {(MAIN, "VAT44"): "47"})
        counted_at = db.scalar(text("SELECT clock_timestamp()"))
        stocktake.resolve_line(first, ids[0], line, [{"reason": "unexplained_loss", "quantity": "3"}], None, TODAY)
        first.commit()
    db.expire_all()
    counted_after = db.get(StocktakeLine, _line(two, "VAT44")["id"]).counted_after_seq
    correction = db.query(EntityEvent).filter(EntityEvent.entity_id == lot.id).order_by(EntityEvent.seq.desc()).first()
    # By now() the correction is the older of the two, so a time would have let the second one through.
    assert began < counted_at and correction.seq > counted_after
    _refused(_resolve(client, two, "VAT44", "unexplained_loss", "3"))
    assert _left(st, lot) == 47


# --- counted before this was kept -------------------------------------------------------------------


def _forget_when_counted(st):
    st["db"].query(StocktakeLine).filter(StocktakeLine.org_id == st["org"].id).update({"counted_after_seq": None})
    st["db"].commit()


def test_a_line_counted_before_the_upgrade_resolves_when_nothing_was_corrected(st):
    lot, body = _short_by_3(st)
    _sale(st, lot)
    _move_out(st, lot)
    _forget_when_counted(st)
    assert _resolve(st["client"], body, "VAT44", "unexplained_loss", "3").status_code == 200
    assert _left(st, lot) == 37


@pytest.mark.parametrize("kept_records", [True, False])
@pytest.mark.parametrize("found_in_car", [True, False])
def test_a_line_counted_before_the_upgrade_never_writes_off_twice(st, kept_records, found_in_car):
    """The first correction may itself be old enough to have no record of what it wrote."""
    client, db = st["client"], st["db"]
    lot = st["lot"]("VAT44", 13)
    in_car, _ = st["repo"].move_lot(st["org"].id, lot.id, "3", st["car"].id, TODAY)
    places = {(MAIN, "VAT44"): "11", (CAR, "VAT44"): "2"} if found_in_car else {(MAIN, "VAT44"): "9"}
    one, two = (_count(client, _start(client), places) for _ in range(2))
    if found_in_car:
        first = _resolve(client, one, "VAT44", "returned", "1", location_id=str(st["car"].id))
        second = CAR
    else:
        first = _resolve(client, one, "VAT44", "unexplained_loss", "1")
        second = MAIN
    assert first.status_code == 200, first.get_json()
    _forget_when_counted(st)
    if not kept_records:
        db.query(StocktakeResolution).filter(StocktakeResolution.org_id == st["org"].id).update({"stock_records": None})
        db.commit()
    stock = _left(st, lot), _left(st, in_car)
    _refused(_resolve(client, two, "VAT44", "unexplained_loss", "1", second))
    assert (_left(st, lot), _left(st, in_car)) == stock
    # One extra count is all it asks for.
    now = {(second, "VAT44"): "1"}
    two = _count(client, two, now)
    missing = _line(two, "VAT44", second)["variance"].lstrip("-")
    assert _resolve(client, two, "VAT44", "unexplained_loss", missing, second).status_code == 200


def test_starting_a_count_does_not_say_it_was_counted(st):
    st["lot"]("VAT44", 50)
    body = _start(st["client"])
    assert st["db"].get(StocktakeLine, _line(body, "VAT44")["id"]).counted_after_seq is None
    assert date.fromisoformat(body["counted_on"]) == TODAY
