"""Plan item 2.6: stock position, counts, and a reason for every difference."""

import csv
import io
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier, current_thread
from time import monotonic, sleep
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.models.stock_location import StockLocation, StockTransfer
from app.core.db.models.stocktake import Stocktake, StocktakeLine, StocktakeResolution
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.domain.inventory_quantity_guard import InventoryQuantityWriteReason, allow_inventory_quantity_write
from app.core.security.tenant_scope import unscoped
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.modules.nz_alcohol import excise
from app.features.compliant.modules.nz_alcohol.module import stocktake_alerts
from app.features.inventory import stocktake
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_excise import GIN, world  # noqa: F401 -- fixture re-export

TODAY = date.today()


@pytest.fixture
def st(world):  # noqa: F811
    db, org = world["db"], world["org"]
    car = StockLocation(org_id=org.id, name="Sam's car", inside_licensed_area=False)
    db.add(car)
    db.commit()
    yield {**world, "car": car}
    db.rollback()
    for model in (StocktakeResolution, StocktakeLine, Stocktake):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.query(InventoryMovement).filter(InventoryMovement.org_id == org.id).delete(synchronize_session=False)
    db.query(InventoryWastage).filter(InventoryWastage.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def _start(client, kind="scheduled"):
    resp = client.post("/api/core/stocktakes", json={"kind": kind})
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


def _count(client, body, name_batch_counts):
    for line in body["lines"]:
        key = (line["place"], line["batch"])
        if key in name_batch_counts:
            resp = client.put(
                f"/api/core/stocktakes/{body['id']}/lines/{line['id']}", json={"counted": name_batch_counts[key]}
            )
            assert resp.status_code == 200, resp.get_json()
            body = resp.get_json()
    return body


def _line(body, batch, place="Licensed area (main)"):
    return next(ln for ln in body["lines"] if ln["batch"] == batch and ln["place"] == place)


MAIN = "Licensed area (main)"


def _set_qty(db, item_id, qty):
    with allow_inventory_quantity_write(InventoryQuantityWriteReason.MANUAL_API_UPDATE):
        db.get(InventoryItem, item_id).quantity = Decimal(qty)
        db.commit()


def test_stock_position_by_place_with_lal_and_lodged_entries(st):
    db, org, client = st["db"], st["org"], st["client"]
    vat44 = st["lot"]("VAT44", 50)
    st["repo"].move_lot(org.id, vat44.id, "6", st["car"].id, TODAY)
    db.add(
        ExciseLodgement(
            org_id=org.id,
            period_start=date(2026, 7, 1),
            period_end=date(2026, 7, 31),
            lodged_on=date(2026, 8, 10),
            entry_reference="=HYPERLINK()",
            snapshot={"lines": [], "total_lal": "1.5", "total_duty": "96.15"},
        )
    )
    db.commit()

    pos = client.get("/api/core/stock-position").get_json()
    main, car = pos["places"]
    assert main["name"] == MAIN and main["inside_licensed_area"] is True
    assert main["lots"][0]["quantity"] == "44" and main["lots"][0]["measure"] == "13.552"  # 44 x 0.7 x 44%
    assert car["name"] == "Sam's car" and car["inside_licensed_area"] is False and car["total_measure"] == "1.848"
    assert pos["declared"][0]["measure"] == "1.5" and pos["labels"]["measure"] == "LAL"
    assert main["lots"][0]["detail"] == "30.8 L at 44%"

    resp = client.get("/api/core/stock-position?format=csv")
    assert resp.status_code == 200 and resp.mimetype == "text/csv"
    rows = list(csv.reader(io.StringIO(resp.get_data(as_text=True))))
    assert [MAIN, "yes", "Finished", GIN, "VAT44", "44", "bottles", "30.8 L at 44%", "13.552"] in rows
    assert any(r[:4] == ["2026-07-01", "2026-07-31", "2026-08-10", "'=HYPERLINK()"] for r in rows)  # no formula


def test_matching_count_finishes_and_a_difference_blocks_finishing(st):
    client = st["client"]
    st["lot"]("VAT44", 50)
    st["lot"]("VAT45", 20)
    body = _start(client)
    assert body["summary"]["not_counted"] == 2
    assert client.post(f"/api/core/stocktakes/{body['id']}/complete").status_code == 409

    bad = client.put(f"/api/core/stocktakes/{body['id']}/lines/{_line(body, 'VAT44')['id']}", json={"counted": "1.5"})
    assert bad.status_code == 400 and "whole" in bad.get_json()["error"]

    body = _count(client, body, {(MAIN, "VAT44"): "50", (MAIN, "VAT45"): "18"})
    assert _line(body, "VAT44")["status"] == "matched"
    short = _line(body, "VAT45")
    assert short["status"] == "open" and short["variance"] == "-2" and short["variance_measure"] == "-0.616"
    assert short["variance_cost"] == "-39.49"  # 0.616 LAL x $64.10
    assert client.post(f"/api/core/stocktakes/{body['id']}/complete").status_code == 409


def test_expected_is_taken_at_count_time_so_sales_during_the_count_are_not_variances(st):
    client = st["client"]
    vat44 = st["lot"]("VAT44", 50)
    body = _start(client)
    st["sell"](vat44, "5", TODAY)
    _set_qty(st["db"], vat44.id, "45")  # what the sale allocation leaves on hand
    body = _count(client, body, {(MAIN, "VAT44"): "45"})
    assert _line(body, "VAT44")["status"] == "matched" and _line(body, "VAT44")["expected"] == "45"


def test_a_shortfall_split_across_a_rep_and_breakage(st):
    db, org, client = st["db"], st["org"], st["client"]
    vat44 = st["lot"]("VAT44", 50)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "43"})
    line = _line(body, "VAT44")
    url = f"/api/core/stocktakes/{body['id']}/lines/{line['id']}/resolve"

    wrong_sum = client.post(url, json={"reasons": [{"reason": "broken", "quantity": "3"}]})
    assert wrong_sum.status_code == 400 and "add up to 7" in wrong_sum.get_json()["error"]
    wrong_kind = client.post(url, json={"reasons": [{"reason": "returned", "quantity": "7"}]})
    assert wrong_kind.status_code == 400
    no_place = client.post(url, json={"reasons": [{"reason": "found_elsewhere", "quantity": "7"}]})
    assert no_place.status_code == 400 and "where" in no_place.get_json()["error"]

    resp = client.post(
        url,
        json={
            "reasons": [
                {"reason": "found_elsewhere", "quantity": "4", "location_id": str(st["car"].id)},
                {"reason": "broken", "quantity": "3", "note": "Dropped case"},
            ]
        },
    )
    assert resp.status_code == 200, resp.get_json()
    body = resp.get_json()
    line = _line(body, "VAT44")
    assert line["status"] == "resolved"
    found, broken = line["resolutions"]
    assert found["place"] == "Sam's car" and found["dutiable"] is True
    assert broken["raise_with_customs"] is True and broken["note"] == "Dropped case"

    db.expire_all()
    assert db.get(InventoryItem, vat44.id).quantity == Decimal("43")
    in_car = db.query(InventoryItem).filter(InventoryItem.location_id == st["car"].id).one()
    assert in_car.quantity == Decimal("4") and in_car.supplier_batch_number == "VAT44"
    assert db.query(InventoryWastage).filter(InventoryWastage.inventory_item_id == vat44.id).count() == 1

    # The 4 in the car are a removal this month; the broken 3 aren't (remission).
    d = excise.draft(db, org.id, TODAY.replace(day=1), "monthly", today=TODAY)
    assert [(r["kind"], r["quantity"]) for r in d["lines"][0]["removals"]] == [("moved_out", "4")]

    assert client.post(url, json={"reasons": [{"reason": "broken", "quantity": "7"}]}).status_code == 400
    (gin,) = client.get(f"/api/core/stocktakes/{body['id']}/reconciliation").get_json()["products"]
    assert gin["variance"] == "-7" and gin["explained"] == "-7"
    assert client.post(f"/api/core/stocktakes/{body['id']}/complete").status_code == 200


def test_unrecorded_removals_and_unexplained_losses_are_dutiable(st):
    db, org, client = st["db"], st["org"], st["client"]
    st["lot"]("VAT44", 50)
    body = _count(client, _start(client, "customs_visit"), {(MAIN, "VAT44"): "45"})
    line = _line(body, "VAT44")
    resp = client.post(
        f"/api/core/stocktakes/{body['id']}/lines/{line['id']}/resolve",
        json={
            "reasons": [
                {"reason": "removed_unrecorded", "quantity": "2", "note": "Tasting samples"},
                {"reason": "unexplained_loss", "quantity": "3"},
            ]
        },
    )
    assert resp.status_code == 200, resp.get_json()
    samples, loss = _line(resp.get_json(), "VAT44")["resolutions"]
    assert samples["dutiable"] and not samples["raise_with_customs"]
    assert loss["dutiable"] and loss["raise_with_customs"] and loss["place"] == stocktake.LOSS_PLACE

    d = excise.draft(db, org.id, TODAY.replace(day=1), "monthly", today=TODAY)
    assert d["lines"][0]["units"] == "5"  # both are removals in this period
    refs = sorted(r["reference"] for r in d["lines"][0]["removals"])
    assert refs == [f"Moved to {stocktake.REMOVED_PLACE}", f"Moved to {stocktake.LOSS_PLACE}"]
    # The system places don't show up as places to pick.
    assert all(p["name"] not in (stocktake.REMOVED_PLACE, stocktake.LOSS_PLACE) for p in resp.get_json()["places"])


def test_surplus_came_back_from_a_rep_or_was_under_recorded(st):
    db, org, client = st["db"], st["org"], st["client"]
    vat44 = st["lot"]("VAT44", 50)
    st["repo"].move_lot(org.id, vat44.id, "6", st["car"].id, TODAY)
    db.commit()
    # Shelf holds 44 per the system; 48 counted: 3 came back from the car, 1 under-recorded.
    body = _count(client, _start(client), {(MAIN, "VAT44"): "48", ("Sam's car", "VAT44"): "3"})
    shelf = _line(body, "VAT44")
    car_line = _line(body, "VAT44", "Sam's car")
    assert shelf["variance"] == "4" and car_line["variance"] == "-3"

    resp = client.post(
        f"/api/core/stocktakes/{body['id']}/lines/{shelf['id']}/resolve",
        json={
            "reasons": [
                {"reason": "returned", "quantity": "3", "location_id": str(st["car"].id)},
                {"reason": "under_recorded", "quantity": "1"},
            ]
        },
    )
    assert resp.status_code == 200, resp.get_json()
    returned, under = _line(resp.get_json(), "VAT44")["resolutions"]
    assert returned["raise_with_customs"] is True and under["raise_with_customs"] is False
    db.expire_all()
    assert db.get(InventoryItem, vat44.id).quantity == Decimal("48")
    d = excise.draft(db, org.id, TODAY.replace(day=1), "monthly", today=TODAY)
    assert d["returns"][0]["quantity"] == "3"  # listed as a possible credit, not subtracted
    # The car's stock was removed when it left: the equation covers the licensed area only.
    (gin,) = client.get(f"/api/core/stocktakes/{body['id']}/reconciliation").get_json()["products"]
    assert gin["expected"] == "44" and gin["counted"] == "48" and gin["explained"] == "4"
    assert d["lines"][0]["units"] == "6"


def test_a_partly_resolved_line_under_investigation_lists_its_whole_difference(st):
    """What the assistant is told about ``open_variances``: the listed difference can include a part
    already applied to stock, and the reconciliation's ``explained`` says how much."""
    db, client = st["db"], st["client"]
    item_id = st["lot"]("VAT44", 50).id
    body = _count(client, _start(client), {(MAIN, "VAT44"): "45"})
    line = _line(body, "VAT44")
    resp = client.post(
        f"/api/core/stocktakes/{body['id']}/lines/{line['id']}/resolve",
        json={"reasons": [{"reason": "broken", "quantity": "3"}, {"reason": "investigating", "quantity": "2"}]},
    )
    assert resp.status_code == 200, resp.get_json()
    db.expire_all()
    assert db.get(InventoryItem, item_id).quantity == Decimal("47")

    (listed,) = client.get("/api/core/stocktakes").get_json()["open_variances"]
    assert (listed["status"], listed["variance"]) == ("investigating", "-5")
    (product,) = client.get(f"/api/core/stocktakes/{body['id']}/reconciliation").get_json()["products"]
    assert product["explained"] == "-3"

    # After a recount the line is open: the listed difference is new and unapplied, the breakage stays applied,
    # and ``explained`` still counts it. The description says all three, so change them together.
    resp = client.put(f"/api/core/stocktakes/{body['id']}/lines/{line['id']}", json={"counted": "45"})
    assert resp.status_code == 200, resp.get_json()
    db.expire_all()
    assert db.get(InventoryItem, item_id).quantity == Decimal("47")
    (listed,) = client.get("/api/core/stocktakes").get_json()["open_variances"]
    assert (listed["status"], listed["variance"]) == ("open", "-2")
    (product,) = client.get(f"/api/core/stocktakes/{body['id']}/reconciliation").get_json()["products"]
    assert product["explained"] == "-3"


def test_investigating_holds_the_line_on_the_alert_list_until_a_recount(st):
    db, org, client = st["db"], st["org"], st["client"]
    st["lot"]("VAT44", 50)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "47"})
    line = _line(body, "VAT44")
    resp = client.post(
        f"/api/core/stocktakes/{body['id']}/lines/{line['id']}/resolve",
        json={"reasons": [{"reason": "investigating", "quantity": "3"}]},
    )
    body = resp.get_json()
    line = _line(body, "VAT44")
    assert line["status"] == "investigating"
    assert line["investigate_until"] == (TODAY + timedelta(days=14)).isoformat()
    assert client.post(f"/api/core/stocktakes/{body['id']}/complete").status_code == 200  # nothing blocks work

    alerts = stocktake_alerts(db, org.id, {}, TODAY)
    (variance,) = [a for a in alerts if a["id"].startswith("stocktake-variance-")]
    assert "-3 bottles" in variance["title"] and "0.924 LAL" in variance["description"]
    assert "$59.23 duty" in variance["description"]  # 0.924 x 64.10
    late = stocktake_alerts(db, org.id, {}, TODAY + timedelta(days=15))
    assert [a for a in late if a["id"].startswith("stocktake-variance-")][0]["overdue"] is True

    # Found them: recount the (finished) stocktake's line.
    resp = client.put(f"/api/core/stocktakes/{body['id']}/lines/{line['id']}", json={"counted": "50"})
    assert resp.status_code == 200 and _line(resp.get_json(), "VAT44")["status"] == "matched"
    assert not [a for a in stocktake_alerts(db, org.id, {}, TODAY) if a["id"].startswith("stocktake-variance-")]


def test_schedule_and_due_reminder(st):
    db, org, client = st["db"], st["org"], st["client"]
    assert stocktake.schedule(db, org.id, {}, TODAY)["next_due"] is None  # nothing to anchor on yet
    assert client.put("/api/core/stocktake-settings", json={"frequency": "weekly"}).status_code == 400
    assert client.put("/api/core/stocktake-settings", json={"bulk_tolerance_percent": "9"}).status_code == 400
    resp = client.put("/api/core/stocktake-settings", json={"frequency": "quarterly", "bulk_tolerance_percent": "1"})
    assert resp.status_code == 200, resp.get_json()

    st["lot"]("VAT44", 50)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "50"})
    client.post(f"/api/core/stocktakes/{body['id']}/complete")
    listing = client.get("/api/core/stocktakes").get_json()
    assert listing["schedule"]["frequency"] == "quarterly"
    assert listing["schedule"]["next_due"] == stocktake._add_months(TODAY, 3).isoformat()

    settings = {"stocktake_frequency": "quarterly"}
    assert not stocktake_alerts(db, org.id, settings, TODAY)
    due_soon = stocktake_alerts(db, org.id, settings, stocktake._add_months(TODAY, 3) - timedelta(days=3))
    assert due_soon[0]["title"].startswith("Stocktake due") and due_soon[0]["overdue"] is False
    assert stocktake._add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)

    assert listing["schedule"]["bulk_tolerance_percent"] == "1"

    # The profile form doesn't wipe the schedule (it doesn't send these keys).
    client.put("/api/compliant/profile", json={"enabled": True, "settings": {"alcohol_product_types": ["spirits"]}})
    assert client.get("/api/core/stocktakes").get_json()["schedule"]["frequency"] == "quarterly"


def test_bulk_liquid_within_tolerance_matches(st):
    client = st["client"]
    st["repo"].create_inventory_item(
        org_id=st["org"].id,
        name="Gin - in tank",
        quantity="1000",
        unit="L",
        inventory_type="work_in_progress",
        supplier_batch_number="VAT59",
        extra_data={"abv_percent": "60"},
    )
    body = _count(client, _start(client), {(MAIN, "VAT59"): "996"})
    assert _line(body, "VAT59")["status"] == "matched"  # 0.4% under, default tolerance 0.5%
    body = _count(client, body, {(MAIN, "VAT59"): "990"})
    tank = _line(body, "VAT59")
    assert tank["status"] == "open" and tank["bulk"] is True


def test_reconciliation_ties_opening_removals_and_losses_to_the_count(st):
    db, client = st["db"], st["client"]
    vat44 = st["lot"]("VAT44", 50)
    first = _count(client, _start(client), {(MAIN, "VAT44"): "50"})
    client.post(f"/api/core/stocktakes/{first['id']}/complete")
    db.query(Stocktake).filter(Stocktake.id == first["id"]).update({"counted_on": TODAY - timedelta(days=40)})
    db.commit()

    st["sell"](vat44, "12", TODAY - timedelta(days=20))
    _set_qty(db, vat44.id, "38")
    st["lot"]("VAT46", 24)  # bottled since
    db.commit()

    second = _count(client, _start(client), {(MAIN, "VAT44"): "36", (MAIN, "VAT46"): "24"})
    rec = client.get(f"/api/core/stocktakes/{second['id']}/reconciliation").get_json()
    (gin,) = rec["products"]
    assert gin["opening"] == "50" and gin["removed"] == "12" and gin["losses"] == "0"
    assert gin["expected"] == "62" and gin["produced_and_in"] == "24"
    assert gin["counted"] == "60" and gin["variance"] == "-2"
    assert rec["since"] == (TODAY - timedelta(days=40)).isoformat()


RECON = ("opening", "produced_and_in", "removed", "losses", "expected", "counted", "variance", "explained")


def _recon(client, body):
    (gin,) = client.get(f"/api/core/stocktakes/{body['id']}/reconciliation").get_json()["products"]
    return tuple(gin[key] for key in RECON)


def _explain(client, body, *reasons):
    url = f"/api/core/stocktakes/{body['id']}/lines/{_line(body, 'VAT44')['id']}/resolve"
    resp = client.post(url, json={"reasons": list(reasons)})
    assert resp.status_code == 200, resp.get_json()


def _counted_before(st, days):
    """An opening count of 50, finished ``days`` ago."""
    lot = st["lot"]("VAT44", 50)
    first = _count(st["client"], _start(st["client"]), {(MAIN, "VAT44"): "50"})
    assert st["client"].post(f"/api/core/stocktakes/{first['id']}/complete").status_code == 200
    _backdate(st, first, days)
    return lot


def _backdate(st, body, days):
    st["db"].query(Stocktake).filter(Stocktake.id == body["id"]).update({"counted_on": TODAY - timedelta(days=days)})
    st["db"].commit()


@pytest.mark.parametrize("resolved_days_later", [0, 5])
def test_what_a_count_wrote_off_is_not_shown_again_as_removed_or_made(st, resolved_days_later):
    """50 counted, 12 sold, then 6 short: 2 taken and not recorded, 1 lost, 1 broken, 2 in the car. All 6 are the
    difference, whether they are explained on the count day or later, here and in the next count."""
    db, client = st["db"], st["client"]
    lot = _counted_before(st, 40)
    st["sell"](lot, "12", TODAY - timedelta(days=20))
    _set_qty(db, lot.id, "38")

    second = _count(client, _start(client), {(MAIN, "VAT44"): "32"})
    _backdate(st, second, resolved_days_later)
    before = _recon(client, second)
    assert before == ("50", "0", "12", "0", "38", "32", "-6", "0")
    _explain(
        client,
        second,
        {"reason": "removed_unrecorded", "quantity": "2"},
        {"reason": "unexplained_loss", "quantity": "1"},
        {"reason": "broken", "quantity": "1"},
        {"reason": "found_elsewhere", "quantity": "2", "location_id": str(st["car"].id)},
    )
    assert _recon(client, second) == (*before[:-1], "-6")
    assert client.post(f"/api/core/stocktakes/{second['id']}/complete").status_code == 200

    if not resolved_days_later:
        _backdate(st, second, 1)  # so the count below is the next one, with those records still outside it
    third = _count(client, _start(client), {(MAIN, "VAT44"): "32"})
    assert _recon(client, third) == ("32", "0", "0", "0", "32", "32", "0", "0")


def test_stock_a_count_brought_back_is_not_also_shown_as_a_return(st):
    client = st["client"]
    lot = _counted_before(st, 40)
    st["repo"].move_lot(st["org"].id, lot.id, "6", st["car"].id, TODAY - timedelta(days=20))
    second = _count(client, _start(client), {(MAIN, "VAT44"): "48", ("Sam's car", "VAT44"): "6"})
    _backdate(st, second, 5)
    _explain(
        client,
        second,
        {"reason": "returned", "quantity": "3", "location_id": str(st["car"].id)},
        {"reason": "under_recorded", "quantity": "1"},
    )
    assert _recon(client, second) == ("50", "0", "6", "0", "44", "48", "4", "4")
    assert client.post(f"/api/core/stocktakes/{second['id']}/complete").status_code == 200
    third = _count(client, _start(client), {(MAIN, "VAT44"): "48"})
    assert _recon(client, third) == ("48", "0", "0", "0", "48", "48", "0", "0")


@pytest.mark.parametrize("reason", ["broken", "removed_unrecorded"])
def test_a_recount_after_part_was_explained_still_shows_the_whole_difference(st, reason):
    """The recount compares with stock as it stands after that part, so the part is put back."""
    client = st["client"]
    _counted_before(st, 40)
    second = _count(client, _start(client), {(MAIN, "VAT44"): "45"})
    _explain(client, second, {"reason": reason, "quantity": "3"}, {"reason": "investigating", "quantity": "2"})
    assert _recon(client, second) == ("50", "0", "0", "0", "50", "45", "-5", "-3")
    second = _count(client, second, {(MAIN, "VAT44"): "45"})
    assert _line(second, "VAT44")["expected"] == "47"
    assert _recon(client, second) == ("50", "0", "0", "0", "50", "45", "-5", "-3")


def test_a_sale_that_matches_a_write_off_is_still_a_removal(st):
    """Told apart by record: same lot, day and quantity as the write-off, but a real removal."""
    db, client = st["db"], st["client"]
    lot = _counted_before(st, 40)
    st["sell"](lot, "2", TODAY)
    _set_qty(db, lot.id, "48")
    second = _count(client, _start(client), {(MAIN, "VAT44"): "46"})
    _explain(client, second, {"reason": "removed_unrecorded", "quantity": "2"})
    assert _recon(client, second) == ("50", "0", "2", "0", "48", "46", "-2", "-2")


def test_another_open_counts_write_off_did_leave_and_older_reasons_stay_as_they_were(st):
    """A visit count wrote off 2 before this one started, so this expected figure is lower by 2 and only
    "removed" says why. A reason from before records were kept can't be told apart, so it still shows as removed."""
    db, client = st["db"], st["client"]
    _counted_before(st, 40)
    visit = _count(client, _start(client, "customs_visit"), {(MAIN, "VAT44"): "48"})
    _backdate(st, visit, 10)
    _explain(client, visit, {"reason": "removed_unrecorded", "quantity": "2"})
    second = _count(client, _start(client), {(MAIN, "VAT44"): "47"})
    _explain(client, second, {"reason": "unexplained_loss", "quantity": "1"})
    assert _recon(client, second) == ("50", "0", "2", "0", "48", "47", "-1", "-1")

    db.query(StocktakeResolution).filter(StocktakeResolution.reason == "unexplained_loss").filter(
        StocktakeResolution.org_id == st["org"].id
    ).update({"stock_records": None})
    db.commit()
    assert _recon(client, second)[1:3] == ("1", "3")


def test_other_tenants_cannot_see_or_touch_a_stocktake(st, db, flask_app):  # noqa: F811
    from tests.test_compliant_routes import _admin_client

    st["lot"]("VAT44", 50)
    body = _start(st["client"])
    other_org, other = _admin_client(db, flask_app)
    try:
        assert other.get(f"/api/core/stocktakes/{body['id']}").status_code == 404
        line = body["lines"][0]["id"]
        assert other.put(f"/api/core/stocktakes/{body['id']}/lines/{line}", json={"counted": "1"}).status_code == 404
    finally:
        from app.core.db.models.organisation import Organisation
        from tests.dag_traversal_helpers import clear_org_synthetic_data

        clear_org_synthetic_data(db, other_org.id)
        db.query(Organisation).filter(Organisation.id == other_org.id).delete(synchronize_session=False)
        db.commit()


def test_a_rejected_resolution_leaves_no_breakage_behind(st):
    db, client = st["db"], st["client"]
    vat44 = st["lot"]("VAT44", 50)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "43"})
    line = _line(body, "VAT44")
    # The second reason is invalid (no place), so the whole resolution must be refused.
    resp = client.post(
        f"/api/core/stocktakes/{body['id']}/lines/{line['id']}/resolve",
        json={"reasons": [{"reason": "broken", "quantity": "3"}, {"reason": "found_elsewhere", "quantity": "4"}]},
    )
    assert resp.status_code == 400
    db.expire_all()
    assert db.query(InventoryWastage).filter(InventoryWastage.inventory_item_id == vat44.id).count() == 0
    assert db.get(InventoryItem, vat44.id).quantity == Decimal("50")


@pytest.mark.parametrize(("counted", "reason"), [("47", "broken"), ("52", "under_recorded")])
def test_stocktake_adjustments_keep_the_lot_history_balanced(st, counted, reason):
    from app.features.inventory.checks.stock_integrity import run_stock_integrity_check

    db, org, client = st["db"], st["org"], st["client"]
    vat44 = st["lot"]("VAT44", 50)
    body = _count(client, _start(client), {(MAIN, "VAT44"): counted})
    line = _line(body, "VAT44")
    quantity = str(abs(int(counted) - 50))
    resp = client.post(
        f"/api/core/stocktakes/{body['id']}/lines/{line['id']}/resolve",
        json={"reasons": [{"reason": reason, "quantity": quantity}]},
    )
    assert resp.status_code == 200, resp.get_json()
    db.expire_all()
    assert db.get(InventoryItem, vat44.id).quantity == Decimal(counted)
    alerts = run_stock_integrity_check(org.id, db).data["system_alerts"]
    assert not [a for a in alerts if a["id"] == f"stock:{vat44.id}:balance_mismatch"], alerts


# --- NAMEID-STOCKTAKE-PLACES: system places and returned stock by identity, never by name ----------


def _system(db, org, kind):
    return db.query(StockLocation).filter(StockLocation.org_id == org.id, StockLocation.system_kind == kind).all()


def test_a_persons_place_with_the_system_name_never_receives_write_offs(st):
    """A place someone made called "Unaccounted loss", inside the licensed area, is never the write-off place."""
    db, org, client = st["db"], st["org"], st["client"]
    theirs = [
        StockLocation(org_id=org.id, name=stocktake.LOSS_PLACE, inside_licensed_area=True),
        StockLocation(org_id=org.id, name=stocktake.REMOVED_PLACE, inside_licensed_area=True),
    ]
    db.add_all(theirs)
    db.commit()
    st["lot"]("VAT44", 50)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "45"})
    resp = client.post(
        f"/api/core/stocktakes/{body['id']}/lines/{_line(body, 'VAT44')['id']}/resolve",
        json={
            "reasons": [
                {"reason": "removed_unrecorded", "quantity": "2"},
                {"reason": "unexplained_loss", "quantity": "3"},
            ]
        },
    )
    assert resp.status_code == 200, resp.get_json()

    db.expire_all()
    for place in theirs:  # nothing went to the person's places
        assert db.query(InventoryItem).filter(InventoryItem.location_id == place.id).count() == 0
    (loss,) = _system(db, org, "stocktake_loss")
    (removed,) = _system(db, org, "stocktake_removed")
    for place, qty in ((loss, 3), (removed, 2)):
        assert place.inside_licensed_area is False and place.id not in {p.id for p in theirs}
        assert place.name.startswith(stocktake.LOSS_PLACE if place is loss else stocktake.REMOVED_PLACE)
        lot = db.query(InventoryItem).filter(InventoryItem.location_id == place.id).one()
        assert lot.quantity == Decimal(qty)

    # Both write-offs left the licensed area: dutiable removals on the entry. In the reconciliation they are the
    # difference this count explained, not removals its expected figure already allowed for.
    d = excise.draft(db, org.id, TODAY.replace(day=1), "monthly", today=TODAY)
    assert d["lines"][0]["units"] == "5"
    (gin,) = client.get(f"/api/core/stocktakes/{body['id']}/reconciliation").get_json()["products"]
    assert (gin["removed"], gin["variance"], gin["explained"]) == ("0", "-5", "-5")

    # Pickers tell the two "Unaccounted loss" places apart and offer the person's, never the system's.
    out = resp.get_json()
    names = [p["name"] for p in out["places"]]
    assert stocktake.LOSS_PLACE in names and loss.name not in names and len(names) == len(set(names))
    samples, lost = _line(out, "VAT44")["resolutions"]
    assert lost["system_place"] is True and lost["place"] != stocktake.LOSS_PLACE
    pos = client.get("/api/core/stock-position").get_json()
    assert {p["name"] for p in pos["places"] if p["system_place"]} == {loss.name, removed.name}
    locs = client.get("/api/core/stock-locations").get_json()["locations"]
    labels = [loc["label"] for loc in locs]
    assert len(labels) == len(set(labels))


def test_renaming_the_system_place_keeps_it(st):
    db, org, client = st["db"], st["org"], st["client"]
    st["lot"]("VAT44", 50)
    st["lot"]("VAT45", 20)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "48", (MAIN, "VAT45"): "19"})

    def lose(batch, qty):
        line = _line(body, batch)
        resp = client.post(
            f"/api/core/stocktakes/{body['id']}/lines/{line['id']}/resolve",
            json={"reasons": [{"reason": "unexplained_loss", "quantity": qty}]},
        )
        assert resp.status_code == 200, resp.get_json()

    lose("VAT44", "2")
    (place,) = _system(db, org, "stocktake_loss")
    place.name = "Write-offs"
    db.commit()
    lose("VAT45", "1")

    db.expire_all()
    assert [p.id for p in _system(db, org, "stocktake_loss")] == [place.id]
    named = db.query(StockLocation).filter(StockLocation.org_id == org.id, StockLocation.name == stocktake.LOSS_PLACE)
    assert named.count() == 0  # no second place made under the old name
    held = db.query(InventoryItem).filter(InventoryItem.location_id == place.id).all()
    assert sorted(i.quantity for i in held) == [Decimal("1"), Decimal("2")]


def test_returned_stock_finds_its_lot_by_the_recorded_move_after_a_rename(st):
    db, org, client = st["db"], st["org"], st["client"]
    vat44 = st["lot"]("VAT44", 50)
    _new, transfer = st["repo"].move_lot(org.id, vat44.id, "6", st["car"].id, TODAY)
    db.commit()
    car_lot_id = transfer.to_item_id
    db.get(InventoryItem, vat44.id).name = "Gin (renamed)"  # the shelf lot is renamed; the car's isn't
    db.commit()

    body = _count(client, _start(client), {(MAIN, "VAT44"): "47", ("Sam's car", "VAT44"): "3"})
    shelf = _line(body, "VAT44")
    resp = client.post(
        f"/api/core/stocktakes/{body['id']}/lines/{shelf['id']}/resolve",
        json={"reasons": [{"reason": "returned", "quantity": "3", "location_id": str(st["car"].id)}]},
    )
    assert resp.status_code == 200, resp.get_json()
    db.expire_all()
    assert db.get(InventoryItem, car_lot_id).quantity == Decimal("3")
    at_main = db.query(InventoryItem).filter(InventoryItem.org_id == org.id, InventoryItem.location_id.is_(None))
    assert sum(i.quantity for i in at_main) == Decimal("47")


def test_returned_stock_never_comes_from_an_unlinked_lot_with_the_same_name_and_batch(st):
    db, org, client = st["db"], st["org"], st["client"]
    vat44 = st["lot"]("VAT44", 50)
    stranger = st["repo"].create_inventory_item(
        org_id=org.id,
        name=vat44.name,
        quantity="6",
        unit="bottles",
        inventory_type=vat44.inventory_type,
        supplier_batch_number="VAT44",
        location_id=st["car"].id,
    )
    db.commit()
    body = _count(client, _start(client), {(MAIN, "VAT44"): "53"})
    resp = client.post(
        f"/api/core/stocktakes/{body['id']}/lines/{_line(body, 'VAT44')['id']}/resolve",
        json={"reasons": [{"reason": "returned", "quantity": "3", "location_id": str(st["car"].id)}]},
    )
    assert resp.status_code == 400 and "enough of this batch" in resp.get_json()["error"]
    db.expire_all()
    assert db.get(InventoryItem, stranger.id).quantity == Decimal("6")


@pytest.mark.parametrize("split", [False, True])
def test_stocktake_returns_stock_after_multiple_moves(st, split):
    db, org, client, repo = (st[key] for key in ("db", "org", "client", "repo"))
    depot = StockLocation(org_id=org.id, name="Depot", inside_licensed_area=False)
    db.add(depot)
    db.commit()
    original = st["lot"]("VAT44", 50)
    car_lot, _ = repo.move_lot(org.id, original.id, "6", st["car"].id, TODAY)
    first, _ = repo.move_lot(org.id, car_lot.id, "3" if split else "6", depot.id, TODAY)
    second = None
    if split:
        first.name = "First fragment"
        db.commit()
        second, _ = repo.move_lot(org.id, car_lot.id, "3", depot.id, TODAY)

    body = _count(client, _start(client), {(MAIN, "VAT44"): "49"})
    resp = client.post(
        f"/api/core/stocktakes/{body['id']}/lines/{_line(body, 'VAT44')['id']}/resolve",
        json={"reasons": [{"reason": "returned", "quantity": "5", "location_id": str(depot.id)}]},
    )
    assert resp.status_code == 200, resp.get_json()
    db.expire_all()
    assert original.quantity == Decimal("46" if split else "49")
    assert first.quantity == Decimal(0 if split else 1)
    if second is not None:
        assert second.quantity == Decimal(1)
    assert sum(
        item.quantity
        for item in db.query(InventoryItem).filter(InventoryItem.org_id == org.id, InventoryItem.location_id.is_(None))
    ) == Decimal(49)


def test_written_off_stock_stays_out_of_the_next_count_and_position_csv(st):
    db, org, client = (st[key] for key in ("db", "org", "client"))
    original = st["lot"]("VAT44", 50)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "45"})
    line_url = f"/api/core/stocktakes/{body['id']}/lines/{_line(body, 'VAT44')['id']}/resolve"
    assert client.post(line_url, json={"reasons": [{"reason": "unexplained_loss", "quantity": "5"}]}).status_code == 200
    assert client.post(f"/api/core/stocktakes/{body['id']}/complete").status_code == 200
    (place,) = _system(db, org, "stocktake_loss")
    (line,) = _start(client)["lines"]
    assert line["item_id"] == str(original.id)
    assert place.name not in client.get("/api/core/stock-position?format=csv").get_data(as_text=True)
    with pytest.raises(ValueError, match="requested 46, available 45"):
        st["repo"].consume_final_product_fifo(org.id, original.source_output_id, "46")
    db.rollback()

    moved = db.query(InventoryItem).filter(InventoryItem.org_id == org.id, InventoryItem.location_id == place.id).one()
    for item, location_id in ((original, str(place.id)), (moved, None)):
        response = client.post(
            f"/api/core/inventory/{item.id}/move", json={"quantity": "1", "to_location_id": location_id}
        )
        assert response.status_code == 400
        assert "physical stock location" in response.get_json()["error"]


@pytest.mark.parametrize("first", ["main", "car"])
@pytest.mark.parametrize("reason", ["unexplained_loss", "removed_unrecorded"])
def test_one_batch_short_in_two_places_is_written_off_from_both(st, first, reason):
    """The write-off place holds a batch once; what is missing from each place joins it (STOCKTAKE-SAME-BATCH-WRITEOFF)."""
    db, org, client = st["db"], st["org"], st["client"]
    main = st["lot"]("VAT44", 50)
    in_car, _ = st["repo"].move_lot(org.id, main.id, "10", st["car"].id, TODAY - timedelta(days=3))
    in_car.expiry_date = TODAY + timedelta(days=400)  # details edited on one of them since
    in_car.extra_data = {**in_car.extra_data, "abv_percent": "43.8"}
    db.commit()
    body = _start(client)
    lots = [main, in_car] if first == "main" else [in_car, main]
    for lot in lots:
        line = next(x for x in body["lines"] if x["item_id"] == str(lot.id))
        url = f"/api/core/stocktakes/{body['id']}/lines/{line['id']}"
        assert client.put(url, json={"counted": str(int(line["expected"]) - 2)}).status_code == 200
        done = client.post(f"{url}/resolve", json={"reasons": [{"reason": reason, "quantity": "2"}]})
        assert done.status_code == 200, done.get_json()
    finished = client.post(f"/api/core/stocktakes/{body['id']}/complete")
    assert finished.status_code == 200, finished.get_json()

    db.expire_all()
    assert (main.quantity, in_car.quantity) == (38, 8)
    kind = "stocktake_loss" if reason == "unexplained_loss" else "stocktake_removed"
    (place,) = _system(db, org, kind)
    assert db.query(InventoryItem).filter(InventoryItem.location_id == place.id).one().quantity == 4
    # Only what was missing from the licensed area is a removal: the car's stock left it days ago.
    moves = db.query(StockTransfer).filter_by(org_id=org.id, to_location_id=place.id).all()
    assert {(m.from_item_id, m.direction, int(m.quantity)) for m in moves} == {
        (main.id, "out", 2),
        (in_car.id, "internal", 2),
    }


def test_batches_from_different_production_runs_are_never_written_off_together(st):
    """Two runs that share a batch number stay apart: the second is refused rather than mixed."""
    db, org = st["db"], st["org"]
    main = st["lot"]("VAT44", 50)
    place = stocktake._system_place(db, org.id, None, "stocktake_loss", stocktake.LOSS_PLACE)
    db.commit()
    in_car, _ = st["repo"].move_lot(org.id, main.id, "10", st["car"].id, TODAY)
    in_car.source_step_name = "Another run"
    db.commit()
    st["repo"].move_lot(org.id, main.id, "2", place.id, TODAY, stocktake_writeoff=True)
    with pytest.raises(ValueError, match="different lot identity"):
        st["repo"].move_lot(org.id, in_car.id, "2", place.id, TODAY, stocktake_writeoff=True)
    db.rollback()


def test_first_writeoffs_in_opposite_orders_reuse_one_place_of_each_kind(st, monkeypatch):
    db, org, client = (st[key] for key in ("db", "org", "client"))
    st["lot"]("VAT44", 50)
    st["lot"]("VAT45", 50)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "48", (MAIN, "VAT45"): "48"})
    before_first_insert = Barrier(2, timeout=10)
    after_first_insert = Barrier(2, timeout=10)
    first_kinds = {}
    system_place = stocktake._system_place

    def track_first_place(session, org_id, site_id, kind, label):
        thread = current_thread()
        if thread in first_kinds:
            return system_place(session, org_id, site_id, kind, label)
        first_kinds[thread] = kind
        before_first_insert.wait()
        place = system_place(session, org_id, site_id, kind, label)
        # If the requests chose different first places, keep both first inserts uncommitted.
        if len(set(first_kinds.values())) == 2:
            after_first_insert.wait()
        return place

    monkeypatch.setattr(stocktake, "_system_place", track_first_place)
    engine, org_id = db.get_bind(), org.id

    def resolve(batch, reasons):
        with unscoped(), Session(engine) as session, session.begin():
            line = session.get(StocktakeLine, UUID(_line(body, batch)["id"]))
            stocktake.resolve_line(
                session, org_id, line, [{"reason": reason, "quantity": "1"} for reason in reasons], None, TODAY
            )

    reasons = ("removed_unrecorded", "unexplained_loss")
    with ThreadPoolExecutor(max_workers=2) as threads:
        first = threads.submit(resolve, "VAT44", reasons)
        second = threads.submit(resolve, "VAT45", reasons[::-1])
        first.result(timeout=20)
        second.result(timeout=20)

    for kind in ("stocktake_removed", "stocktake_loss"):
        (place,) = _system(db, org, kind)
        assert (
            db.query(InventoryItem)
            .filter(InventoryItem.org_id == org_id, InventoryItem.location_id == place.id)
            .count()
            == 2
        )


def test_place_labels_tell_colliding_names_apart_without_ids(db):
    from uuid import uuid4

    from app.features.inventory.stock_locations import MAIN_PLACE, place_labels

    org_id = uuid4()

    def loc(name, minute, kind=None):
        from datetime import UTC, datetime

        return StockLocation(
            id=uuid4(),
            org_id=org_id,
            name=name,
            system_kind=kind,
            created_at=datetime(2026, 1, 1, 0, minute, tzinfo=UTC),
        )

    mine, system, other, main_twin, solo, suffix, inside = (
        loc("Unaccounted loss", 1),
        loc("Unaccounted loss", 2, "stocktake_loss"),
        loc("unaccounted loss ", 3),
        loc(MAIN_PLACE, 4),
        loc("Sam's car", 5),
        loc("Unaccounted loss (stocktake)", 6),
        loc("Sam's car (outside)", 7),
    )
    inside.inside_licensed_area = True
    locations = {x.id: x for x in (mine, system, other, main_twin, solo, suffix, inside)}
    labels = place_labels(db, org_id, locations)
    assert labels[mine.id] == "Unaccounted loss"
    assert labels[system.id].startswith("Unaccounted loss (stocktake")
    assert labels[suffix.id] == "Unaccounted loss (stocktake)"
    assert labels[other.id] == "unaccounted loss (3)"
    assert labels[main_twin.id] == f"{MAIN_PLACE} (2)"
    assert labels[solo.id] == "Sam's car"
    assert not any(str(x) in "".join(labels.values()) for x in labels)
    picker_labels = place_labels(db, org_id, locations, outside_suffix=" (outside)")
    for choices in (labels, picker_labels):
        assert len(choices) == len({label.casefold() for label in choices.values()})


def test_stale_line_cannot_repeat_a_writeoff_or_recount(st):
    db, org, client = st["db"], st["org"], st["client"]
    lot = st["lot"]("VAT44", 50)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "47"})
    line_id = UUID(_line(body, "VAT44")["id"])
    reasons = [{"reason": "unexplained_loss", "quantity": "3"}]
    with Session(db.get_bind()) as first, Session(db.get_bind()) as second:
        left = first.get(StocktakeLine, line_id)
        stale = second.get(StocktakeLine, line_id)
        stocktake.resolve_line(first, org.id, left, reasons, None, TODAY)
        first.commit()
        with pytest.raises(ValueError, match="nothing left"):
            stocktake.resolve_line(second, org.id, stale, reasons, None, TODAY)
        second.rollback()
        with pytest.raises(ValueError, match="already been resolved"):
            stocktake.record_count(second, stale, "47")
    db.refresh(lot)
    assert lot.quantity == 47
    assert db.query(StocktakeResolution).filter_by(org_id=org.id, line_id=line_id).count() == 1
    assert db.query(StockTransfer).filter_by(org_id=org.id).count() == 1
    draft = excise.draft(db, org.id, TODAY.replace(day=1), "monthly", today=TODAY)
    assert draft["lines"][0]["units"] == "3"
    assert len(draft["lines"][0]["removals"]) == 1


def test_recount_refreshes_a_finished_stocktake(st):
    db, client = st["db"], st["client"]
    st["lot"]("VAT44", 50)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "50"})
    with Session(db.get_bind()) as other:
        stale = other.get(Stocktake, UUID(body["id"]))
        line = other.get(StocktakeLine, UUID(_line(body, "VAT44")["id"]))
        assert client.post(f"/api/core/stocktakes/{body['id']}/complete").status_code == 200
        with pytest.raises(ValueError, match="finished"):
            stocktake.record_count(other, line, "47")
        assert stale.status == "done"


def _until_waiting(first, pending):
    """Return once the pending request waits on our transaction, however slow the machine is."""
    blocked = text("""
        SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted
                       AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))
    """)
    deadline = monotonic() + 10
    while not first.scalar(blocked):
        assert not pending.done(), pending.result().status_code
        assert monotonic() < deadline, "the request never waited"
        sleep(0.02)


@pytest.mark.parametrize("operation", ["resolve", "complete"])
def test_concurrent_request_waits_for_the_uncommitted_edit(st, operation):
    db, org, client = st["db"], st["org"], st["client"]
    lot = st["lot"]("VAT44", 50)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "47" if operation == "resolve" else "50"})
    line_id = UUID(_line(body, "VAT44")["id"])
    reasons = [{"reason": "unexplained_loss", "quantity": "3"}]
    url = f"/api/core/stocktakes/{body['id']}"
    with ThreadPoolExecutor(max_workers=1) as pool, unscoped(), Session(db.get_bind()) as first:
        line = first.get(StocktakeLine, line_id)
        if operation == "resolve":
            stocktake.resolve_line(first, org.id, line, reasons, None, TODAY)
            pending = pool.submit(client.post, f"{url}/lines/{line_id}/resolve", json={"reasons": reasons})
        else:
            stocktake.record_count(first, line, "47")
            pending = pool.submit(client.post, f"{url}/complete")

        _until_waiting(first, pending)
        first.commit()
        response = pending.result(timeout=10)
    if operation == "resolve":
        assert response.status_code == 400
        assert "nothing left to resolve" in response.get_json()["error"]
        db.refresh(lot)
        assert lot.quantity == 47
        assert db.query(StocktakeResolution).filter_by(org_id=org.id, line_id=line_id).count() == 1
        assert db.query(StockTransfer).filter_by(org_id=org.id).count() == 1
    else:
        assert response.status_code == 409
        assert "resolve or investigate" in response.get_json()["error"]


@pytest.mark.parametrize("operation", ["count", "resolve", "complete"])
def test_the_organisation_is_locked_before_the_count(st, operation):
    """Closing an account or changing its sites holds the organisation. A request that waits for it while already
    holding the count or the line could leave each waiting on the other."""
    db, org, client = st["db"], st["org"], st["client"]
    st["lot"]("VAT44", 50)
    body = _count(client, _start(client), {(MAIN, "VAT44"): "50" if operation == "complete" else "47"})
    line_id = _line(body, "VAT44")["id"]
    url = f"/api/core/stocktakes/{body['id']}"
    send = {
        "count": lambda: client.put(f"{url}/lines/{line_id}", json={"counted": "48"}),
        "resolve": lambda: client.post(
            f"{url}/lines/{line_id}/resolve", json={"reasons": [{"reason": "unexplained_loss", "quantity": "3"}]}
        ),
        "complete": lambda: client.post(f"{url}/complete"),
    }[operation]
    with ThreadPoolExecutor(max_workers=1) as pool, unscoped(), Session(db.get_bind()) as first:
        first.execute(text("SELECT id FROM organisations WHERE id=:id FOR NO KEY UPDATE"), {"id": org.id})
        pending = pool.submit(send)
        try:
            _until_waiting(first, pending)
            for table, row in (("stocktakes", body["id"]), ("stocktake_lines", line_id)):
                first.execute(text(f"SELECT id FROM {table} WHERE id=:id FOR UPDATE NOWAIT"), {"id": row})
        finally:
            first.rollback()
        assert pending.result(timeout=10).status_code == 200


def _resolve_during(st, body, reason, change):
    """Resolve VAT44's difference while another transaction has changed its lot and not yet committed."""
    db, client = st["db"], st["client"]
    url = f"/api/core/stocktakes/{body['id']}/lines/{_line(body, 'VAT44')['id']}/resolve"
    with ThreadPoolExecutor(max_workers=1) as pool, unscoped(), Session(db.get_bind()) as first:
        change(first)
        pending = pool.submit(client.post, url, json={"reasons": [reason]})
        try:
            _until_waiting(first, pending)
        finally:
            first.commit()
        return pending.result(timeout=10)


def test_a_return_adds_to_what_the_lot_holds_now(st):
    db, org, client, repo = st["db"], st["org"], st["client"], st["repo"]
    lot = st["lot"]("VAT44", 15)
    shed = StockLocation(org_id=org.id, name="Shed", inside_licensed_area=True)
    db.add(shed)
    db.commit()
    in_car, _ = repo.move_lot(org.id, lot.id, "3", st["car"].id, TODAY)
    in_shed, _ = repo.move_lot(org.id, lot.id, "2", shed.id, TODAY)
    places = {(MAIN, "VAT44"): "11", ("Sam's car", "VAT44"): "3", ("Shed", "VAT44"): "2"}
    body = _count(client, _start(client), places)
    reason = {"reason": "returned", "quantity": "1", "location_id": str(st["car"].id)}
    shed_lot = in_shed.id

    answer = _resolve_during(
        st,
        body,
        reason,
        lambda other: InventoryRepository(other).move_lot(org.id, shed_lot, "2", None, TODAY, commit=False),
    )
    assert answer.status_code == 200, answer.get_json()
    for each in (lot, in_car, in_shed):
        db.refresh(each)
    assert (lot.quantity, in_car.quantity, in_shed.quantity) == (13, 2, 0)  # 10 + 2 + 1: none is lost


@pytest.mark.parametrize(
    ("reason", "counted", "left", "after"),
    [
        ("broken", "47", 45, 42),
        ("under_recorded", "52", 45, 47),
        ("removal_not_happened", "52", 45, 47),
        ("unexplained_gain", "52", 45, 47),
        ("broken", "47", 2, None),
    ],
)
def test_a_correction_keeps_a_sale_made_at_the_same_moment(st, reason, counted, left, after):
    db, client = st["db"], st["client"]
    lot = st["lot"]("VAT44", 50)
    body = _count(client, _start(client), {(MAIN, "VAT44"): counted})
    quantity = str(abs(int(counted) - 50))
    lot_id = lot.id

    def sell(other):
        with allow_inventory_quantity_write(InventoryQuantityWriteReason.MANUAL_API_UPDATE):
            other.get(InventoryItem, lot_id).quantity = Decimal(left)
            other.flush()

    answer = _resolve_during(st, body, {"reason": reason, "quantity": quantity}, sell)
    db.refresh(lot)
    if after is None:  # not enough is left to have broken
        assert answer.status_code == 400 and "Only 2 bottles" in answer.get_json()["error"], answer.get_json()
        assert lot.quantity == left
        assert db.query(InventoryWastage).filter_by(org_id=st["org"].id).count() == 0
    else:
        assert answer.status_code == 200, answer.get_json()
        assert lot.quantity == after


def test_a_move_adds_to_what_the_other_lot_holds_now(st):
    """The same for an ordinary move, in a session that read the other lot before it changed."""
    db, org, repo = st["db"], st["org"], st["repo"]
    lot = st["lot"]("VAT44", 15)
    in_car, _ = repo.move_lot(org.id, lot.id, "3", st["car"].id, TODAY)
    with unscoped(), Session(db.get_bind()) as other:
        held = other.get(InventoryItem, lot.id)
        assert held.quantity == 12
        other.commit()
        held = other.get(InventoryItem, lot.id)
        _set_qty(db, lot.id, 20)
        InventoryRepository(other).move_lot(org.id, in_car.id, "1", None, TODAY)
    db.refresh(lot)
    assert lot.quantity == 21
