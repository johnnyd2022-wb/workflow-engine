"""Wastage recorded after a count: the same bottles, or a separate loss? (WB STOCKTAKE-WASTAGE-SAME-SHORTAGE)

Only the person counting can say, so resolving the line shows them what was recorded and asks. The same bottles
means counting again; a separate loss is resolved as usual, and the resolution keeps that answer.
"""

# ruff: noqa: F811 -- re-exported pytest fixtures
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.core.db import engine
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.models.stocktake import StocktakeLine, StocktakeResolution
from app.core.security.tenant_scope import unscoped
from app.features.inventory import stocktake
from tests.factories import UserFactory
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_excise import world  # noqa: F401
from tests.test_stocktake import MAIN, _count, _line, _start, st  # noqa: F401


def _waste(st, lot, quantity=3, reason="Dropped"):
    body = {"entries": [{"inventory_item_id": str(lot.id), "quantity_wasted": quantity, "reason": reason}]}
    answer = st["client"].post("/api/core/inventory/wastage", json=body)
    assert answer.status_code == 201, answer.get_json()
    return answer.get_json()["wastage_records"][0]["id"]


def _resolve(st, body, reason="unexplained_loss", quantity="3", different=(), batch="VAT44"):
    url = f"/api/core/stocktakes/{body['id']}/lines/{_line(body, batch)['id']}/resolve"
    reasons = [{"reason": reason, "quantity": quantity}]
    answer = (
        {"different_wastage_ids": list(different), "count_ref": _line(body, batch)["count_ref"]} if different else {}
    )
    return st["client"].post(url, json={"reasons": reasons, **answer})


def _counted(st, counted="47"):
    """VAT44: 50 on hand, ``counted`` found in a stocktake that is still open."""
    lot = st["lot"]("VAT44", 50)
    return lot, _count(st["client"], _start(st["client"]), {(MAIN, "VAT44"): counted})


def _left(st, lot):
    st["db"].expire_all()
    return lot.quantity


def test_it_shows_the_wastage_and_changes_nothing_until_answered(st):
    lot, body = _counted(st)
    wastage = _waste(st, lot)
    answer = _resolve(st, body)
    assert answer.status_code == 409, answer.get_json()
    assert "Say whether it is part of this shortage" in answer.get_json()["error"]
    (shown,) = answer.get_json()["wastage"]
    record = st["db"].get(InventoryWastage, wastage)
    assert shown == {
        "id": wastage,
        "quantity": "3",
        "unit": "bottles",
        "recorded_at": record.recorded_at.isoformat(),
        "recorded_by": record.recorded_by,
        "reason": "Dropped",
    }
    assert _left(st, lot) == 47
    assert st["db"].query(StocktakeResolution).filter_by(org_id=st["org"].id).count() == 0


def test_it_names_who_recorded_it(st):
    lot, body = _counted(st)
    record = st["db"].get(InventoryWastage, _waste(st, lot))
    someone = UserFactory(org_id=st["org"].id, first_name="Robin", last_name="Hale")
    record.recorded_by = someone.email
    st["db"].commit()
    assert _resolve(st, body).get_json()["wastage"][0]["recorded_by"] == "Robin Hale"


def test_the_same_bottles_are_counted_again_and_leave_stock_once(st):
    lot, body = _counted(st)
    _waste(st, lot)
    assert _resolve(st, body).status_code == 409
    body = _count(st["client"], body, {(MAIN, "VAT44"): "47"})
    assert _line(body, "VAT44")["status"] == "matched"
    assert _left(st, lot) == 47


def test_a_separate_loss_is_resolved_and_the_answer_is_kept(st):
    lot, body = _counted(st)
    wastage = _waste(st, lot, 5)
    done = _resolve(st, body, different=[wastage])
    assert done.status_code == 200, done.get_json()
    assert _left(st, lot) == 42
    (resolution,) = _line(done.get_json(), "VAT44")["resolutions"]
    (kept,) = resolution["separate_wastage"]
    assert (kept["id"], kept["quantity"], kept["reason"]) == (wastage, "5", "Dropped")


def test_a_split_shortage_keeps_the_answer_on_every_part(st):
    lot, body = _counted(st)
    wastage = _waste(st, lot)
    url = f"/api/core/stocktakes/{body['id']}/lines/{_line(body, 'VAT44')['id']}/resolve"
    reasons = [{"reason": "broken", "quantity": "1"}, {"reason": "unexplained_loss", "quantity": "2"}]
    done = st["client"].post(
        url,
        json={"reasons": reasons, "different_wastage_ids": [wastage], "count_ref": _line(body, "VAT44")["count_ref"]},
    )
    assert done.status_code == 200, done.get_json()
    kept = [r["separate_wastage"][0]["id"] for r in _line(done.get_json(), "VAT44")["resolutions"]]
    assert kept == [wastage, wastage]
    assert _left(st, lot) == 44


def test_wastage_recorded_while_they_decide_is_asked_about_too(st):
    lot, body = _counted(st)
    first = _waste(st, lot, 1)
    second = _waste(st, lot, 2, "Cracked")
    answer = _resolve(st, body, different=[first])
    assert answer.status_code == 409
    assert [row["id"] for row in answer.get_json()["wastage"]] == [first, second]
    assert _resolve(st, body, different=[first, second]).status_code == 200
    assert _left(st, lot) == 44


@pytest.mark.parametrize("answered", [True, False], ids=["after-the-question", "without-being-asked"])
def test_an_answer_for_one_count_is_not_used_for_a_later_one_of_the_same_size(st, answered):
    """Codex on !1066: A is asked about 3 wasted. B counts again and is 3 short of what is left, for another reason."""
    lot, page_a = _counted(st)
    wastage = _waste(st, lot)
    assert _resolve(st, page_a).status_code == 409
    page_b = _count(st["client"], page_a, {(MAIN, "VAT44"): "44"})
    assert _line(page_b, "VAT44")["variance"] == _line(page_a, "VAT44")["variance"] == "-3"

    url = f"/api/core/stocktakes/{page_a['id']}/lines/{_line(page_a, 'VAT44')['id']}/resolve"
    body = {
        "reasons": [{"reason": "unexplained_loss", "quantity": "3"}],
        "count_ref": _line(page_a, "VAT44").get("count_ref"),
    }
    if answered:
        body["different_wastage_ids"] = [wastage]
    stale = st["client"].post(url, json=body)
    assert stale.status_code == 400 and "counted again after you opened it" in stale.get_json()["error"]
    if answered:
        without = {key: value for key, value in body.items() if key != "count_ref"}
        assert st["client"].post(url, json=without).status_code == 400, "an answer has to say which count it is for"
    assert _left(st, lot) == 47
    assert st["db"].query(StocktakeResolution).filter_by(org_id=st["org"].id).count() == 0
    assert _resolve(st, page_b).status_code == 200


def test_counts_with_no_stock_event_between_them_are_still_told_apart(st):
    """Codex on !1066: the version before this one records wastage without an event, so nothing moved the event order."""
    lot, page_a = _counted(st)
    wastage = _waste(st, lot)
    st["db"].query(EntityEvent).filter_by(org_id=st["org"].id, event_type="inventory_item.wasted").delete()
    st["db"].commit()
    assert _resolve(st, page_a).status_code == 409
    page_b = _count(st["client"], page_a, {(MAIN, "VAT44"): "44"})
    seqs = st["db"].query(StocktakeLine.counted_after_seq).filter_by(org_id=st["org"].id).distinct().all()
    assert len(seqs) == 1 and _line(page_b, "VAT44")["variance"] == _line(page_a, "VAT44")["variance"] == "-3"
    stale = _resolve(st, page_a, different=[wastage])
    assert stale.status_code == 400 and "counted again after you opened it" in stale.get_json()["error"]
    assert _left(st, lot) == 47
    assert st["db"].query(StocktakeResolution).filter_by(org_id=st["org"].id).count() == 0
    assert _resolve(st, page_b, different=[wastage]).status_code == 200


def test_every_count_has_its_own_number(st):
    _lot, body = _counted(st)
    seen = [_line(body, "VAT44")["count_ref"]]
    for counted in ("47", "46", "47"):
        body = _count(st["client"], body, {(MAIN, "VAT44"): counted})
        seen.append(_line(body, "VAT44")["count_ref"])
    assert seen == ["1", "2", "3", "4"]


def test_two_counts_at_once_do_not_share_a_number(st):
    """Both have read the line at its first count before either takes the lock."""
    lot, body = _counted(st)
    line_id, both = _line(body, "VAT44")["id"], threading.Barrier(2, timeout=20)

    def count_again(counted):
        with Session(engine) as session, unscoped():
            line = session.get(StocktakeLine, line_id)
            both.wait()
            stocktake.record_count(session, line, counted)
            number = line.count_number
            session.commit()
            return number

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(count_again, ("46", "45"))) == [2, 3]


@pytest.mark.parametrize("words", ["manual_correction", "manual_edit", "stock_transfer"])
def test_wastage_is_wastage_whatever_reason_is_typed(st, words):
    """Codex on !1066: these are also codes that stock changes are recorded with."""
    lot, body = _counted(st)
    _waste(st, lot, reason=words)
    assert _resolve(st, body).status_code == 409
    assert _resolve(st, body, "investigating").status_code == 200
    over = st["lot"]("VAT45", 50)
    body = _count(st["client"], _start(st["client"]), {(MAIN, "VAT45"): "52"})
    _waste(st, over, reason=words)
    assert _resolve(st, body, "unexplained_gain", "2", batch="VAT45").status_code == 200


def test_wastage_the_count_already_saw_is_not_asked_about(st):
    lot, client = st["lot"]("VAT44", 50), st["client"]
    body = _start(client)
    _waste(st, lot, 5)
    body = _count(client, body, {(MAIN, "VAT44"): "42"})
    done = _resolve(st, body)
    assert done.status_code == 200, done.get_json()
    assert _line(done.get_json(), "VAT44")["resolutions"][0]["separate_wastage"] == []


def test_wastage_of_another_batch_is_not_asked_about(st):
    _lot, body = _counted(st)
    _waste(st, st["lot"]("VAT45", 20))
    assert _resolve(st, body).status_code == 200


def test_a_surplus_and_a_line_held_open_do_not_ask(st):
    over, short = st["lot"]("VAT44", 50), st["lot"]("VAT45", 50)
    body = _count(st["client"], _start(st["client"]), {(MAIN, "VAT44"): "52", (MAIN, "VAT45"): "47"})
    _waste(st, over)
    _waste(st, short)
    assert _resolve(st, body, "unexplained_gain", "2").status_code == 200
    assert _resolve(st, body, "investigating", batch="VAT45").status_code == 200


def test_a_customers_broken_return_is_not_asked_about(st):
    """It arrived and was written off at once, so it never was one of the bottles counted."""
    lot, body = _counted(st)
    wastage = _waste(st, lot)
    movement = st["db"].query(InventoryMovement).filter_by(source_wastage_id=wastage).one()
    movement.movement_metadata = {**movement.movement_metadata, "customer_return": True}
    flag_modified(movement, "movement_metadata")
    st["db"].commit()
    assert _resolve(st, body).status_code == 200


def test_wastage_or_a_count_from_before_the_order_was_kept_is_asked_about(st):
    lot, body = _counted(st)
    wastage, db = _waste(st, lot), st["db"]
    db.query(EntityEvent).filter_by(org_id=st["org"].id, event_type="inventory_item.wasted").delete()
    db.commit()
    assert _resolve(st, body).status_code == 409
    db.query(StocktakeLine).filter_by(org_id=st["org"].id).update({"counted_after_seq": None})
    db.commit()
    assert _resolve(st, body).status_code == 409
    body = st["client"].get(f"/api/core/stocktakes/{body['id']}").get_json()
    assert _resolve(st, body, different=[wastage]).status_code == 200


def test_the_wastage_page_writes_an_event_for_the_activity_page(st):
    lot, _body = _counted(st)
    wastage = _waste(st, lot)
    (event,) = st["db"].query(EntityEvent).filter_by(org_id=st["org"].id, event_type="inventory_item.wasted")
    assert (event.entity_id, event.payload["wastage_id"], float(event.payload["quantity_wasted"])) == (
        lot.id,
        wastage,
        3,
    )
