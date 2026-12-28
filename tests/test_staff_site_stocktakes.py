"""Stocktakes for someone limited to some sites (S2S-SITES-STAFF): they count their own sites, explain what is
missing or over there, and see nothing of a count anywhere else.

``SELECTED_SITE_ROLES_ACTIVE`` stays off in the code; these tests turn it on to prove what it would open."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.models.org_role import OrgRole
from app.core.db.models.site import Site
from app.core.db.models.stock_location import StockLocation, StockTransfer
from app.core.db.models.stocktake import Stocktake, StocktakeLine, StocktakeResolution
from app.core.security.staff_site_roles import lock_role_administration, replace_site_config
from app.core.security.staff_site_scope import load_staff_site_scope
from app.features.compliant.platform import stock_measures
from app.features.inventory import site_places
from app.features.inventory.site_counting import locked_own_count
from app.features.inventory.site_places import BOUNDARY, NOT_HERE
from app.features.inventory.site_recording import chosen_site
from tests.factories import InventoryItemFactory
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_custom_roles import org  # noqa: F401
from tests.test_staff_site_recording import _blocked
from tests.test_staff_site_stock import PAGE, _staff, switched_on, two_sites  # noqa: F401

API = "/api/core/stocktakes"
POSITION = "/api/core/stock-position"
CHOOSE = "Choose one of your sites."


def _start(client, site=None, **more):
    return client.post(API, json={**({"site_id": str(getattr(site, "id", site))} if site else {}), **more})


def _line(client, count_id, item_id):
    body = client.get(f"{API}/{count_id}").get_json()
    return next(line["id"] for line in body["lines"] if line["item_id"] == str(item_id))


def _count(client, count_id, line_id, counted):
    return client.put(f"{API}/{count_id}/lines/{line_id}", json={"counted": counted})


def _resolve(client, count_id, line_id, reason, quantity="3", **more):
    part = {"reason": reason, "quantity": quantity, **more}
    return client.post(f"{API}/{count_id}/lines/{line_id}/resolve", json={"reasons": [part]})


@pytest.fixture
def counts(two_sites, db):
    """Twenty bottles at each site, and an open count at the shed, at the bond store and of the whole business."""
    o, admin, shed, bond, _mine, _theirs = two_sites
    mine, theirs = (
        InventoryItemFactory(
            org_id=o.id,
            site_id=site.id,
            name=name,
            inventory_type="final_product",
            quantity="20",
            unit="bottles",
            supplier_batch_number="B-1",
        ).id
        for site, name in ((shed, "Shed gin"), (bond, "Secret bond gin"))
    )
    db.commit()
    rack = StockLocation(org_id=o.id, name="Rack", site_id=shed.id, inside_licensed_area=True)
    vault = StockLocation(org_id=o.id, name="Secret vault", site_id=bond.id)
    porch = StockLocation(org_id=o.id, name="Porch", site_id=shed.id)
    db.add_all([rack, porch, vault])
    db.commit()
    here, there, whole = (_start(admin, site).get_json()["id"] for site in (shed, bond, bond))
    # Counted before sites were on: it names no site, and lines from both.
    line = db.query(StocktakeLine).filter(StocktakeLine.stocktake_id == UUID(whole)).one()
    db.query(Stocktake).filter(Stocktake.id == UUID(whole)).update({"site_id": None}, synchronize_session=False)
    db.add(
        StocktakeLine(
            org_id=o.id, stocktake_id=UUID(whole), inventory_item_id=mine, expected_quantity=20, unit=line.unit
        )
    )
    db.commit()
    yield SimpleNamespace(
        org_id=o.id, admin=admin, shed=shed, bond=bond, mine=mine, theirs=theirs, rack=rack.id, porch=porch.id, vault=vault.id,
        here=here, there=there, whole=whole,
    )  # fmt: skip
    db.rollback()
    db.execute(text("SELECT set_config('app.migration_mode','1',true)"))
    for model in (StocktakeResolution, StocktakeLine, Stocktake, InventoryMovement, InventoryWastage, StockTransfer):
        db.query(model).filter(model.org_id == o.id).delete(synchronize_session=False)
    db.commit()


def _books(db, org_id):
    """Everything a count can write: what a refusal must leave alone."""
    db.expire_all()
    db.rollback()
    of = {"org_id": org_id}
    return (
        set(db.query(InventoryItem.id, InventoryItem.location_id, InventoryItem.quantity).filter_by(**of)),
        set(db.query(Stocktake.id, Stocktake.site_id, Stocktake.status).filter_by(**of)),
        set(db.query(StocktakeLine.id, StocktakeLine.counted_quantity, StocktakeLine.status).filter_by(**of)),
        db.query(StocktakeResolution).filter_by(**of).count(),
        db.query(StockLocation).filter_by(**of).count(),
    )


def _held(db, item_id):
    db.expire_all()
    return db.query(InventoryItem.quantity).filter(InventoryItem.id == item_id).scalar()


# ---- at their own site -----------------------------------------------------------------------------------------


def test_they_count_their_site_explain_what_is_missing_and_finish(counts, db, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    made = _start(staff)  # their only site
    assert made.status_code == 201, made.get_json()
    body = made.get_json()
    assert (body["site_id"], body["site"]) == (str(counts.shed.id), counts.shed.name)
    assert [line["item_id"] for line in body["lines"]] == [str(counts.mine)]
    line = body["lines"][0]["id"]
    short = _count(staff, body["id"], line, "17")
    assert short.status_code == 200 and short.get_json()["summary"]["to_resolve"] == 1
    early = staff.post(f"{API}/{body['id']}/complete")
    assert early.status_code == 409
    explained = _resolve(staff, body["id"], line, "broken")
    assert explained.status_code == 200, explained.get_json()
    assert _held(db, counts.mine) == 17
    done = staff.post(f"{API}/{body['id']}/complete")
    assert (done.status_code, done.get_json()["status"]) == (200, "done")
    assert _held(db, counts.theirs) == 20


@pytest.mark.parametrize(
    "reason, counted, left",
    [
        ("removed_unrecorded", "17", 17),
        ("unexplained_loss", "17", 17),
        ("investigating", "17", 20),
        ("removal_not_happened", "23", 23),
        ("under_recorded", "23", 23),
        ("unexplained_gain", "23", 23),
    ],
)
def test_every_reason_that_moves_nothing_works(counts, db, flask_app, switched_on, reason, counted, left):
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    line = _line(staff, counts.here, counts.mine)
    assert _count(staff, counts.here, line, counted).status_code == 200
    explained = _resolve(staff, counts.here, line, reason)
    assert explained.status_code == 200, explained.get_json()
    assert explained.get_json()["lines"][0]["resolutions"][0]["reason"] == reason
    assert _held(db, counts.mine) == left


def test_with_two_sites_they_say_which(counts, db, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed, counts.bond)
    before = _books(db, counts.org_id)
    refused = _start(staff)
    assert (refused.status_code, refused.get_json()) == (400, {"error": CHOOSE})
    assert _books(db, counts.org_id) == before
    assert _start(staff, counts.bond).get_json()["site_id"] == str(counts.bond.id)


def test_no_count_starts_at_a_site_that_is_not_theirs(counts, db, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    before = _books(db, counts.org_id)
    answers = {(r.status_code, r.get_data(as_text=True)) for r in (_start(staff, s) for s in (counts.bond, uuid4()))}
    assert answers == {(400, '{"error":"' + CHOOSE + '"}\n')}
    # An area at the other site is as empty as one that doesn't exist.
    areas = [_start(staff, location_id=str(area)) for area in (counts.vault, uuid4())]
    assert {(r.status_code, r.get_data(as_text=True)) for r in areas} == {
        (400, '{"error":"There\'s no finished or in-progress stock to count here"}\n')
    }
    assert _books(db, counts.org_id) == before


# ---- a count anywhere else -------------------------------------------------------------------------------------


def test_a_count_elsewhere_is_as_if_it_did_not_exist(counts, db, flask_app, switched_on):
    """Another site's, one of the whole business, and an unknown id: one answer, and nothing written."""
    there = _line(counts.admin, counts.there, counts.theirs)
    whole = _line(counts.admin, counts.whole, counts.mine)  # their own lot, in a count that isn't theirs
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    here = _line(staff, counts.here, counts.mine)
    before = _books(db, counts.org_id)
    others = [(counts.there, there), (counts.whole, whole), (str(uuid4()), str(uuid4()))]
    asked = {
        "read": [staff.get(f"{API}/{c}") for c, _ in others],
        "count": [_count(staff, c, line, "1") for c, line in others],
        "count under theirs": [_count(staff, counts.here, line, "1") for _, line in others],
        "count theirs under it": [_count(staff, c, here, "1") for c, _ in others],
        "count badly": [_count(staff, c, line, "x") for c, line in others],
        "explain": [_resolve(staff, c, line, "broken") for c, line in others],
        "explain under theirs": [_resolve(staff, counts.here, line, "broken") for _, line in others],
        "explain by moving": [_resolve(staff, c, line, "found_elsewhere") for c, line in others],
        "finish": [staff.post(f"{API}/{c}/complete") for c, _ in others],
    }
    for what, responses in asked.items():
        assert {r.status_code for r in responses} == {404}, what
        assert len({r.get_data(as_text=True) for r in responses}) == 1, what
    assert _books(db, counts.org_id) == before


def test_a_finished_count_elsewhere_is_still_unknown(counts, db, flask_app, switched_on):
    db.query(Stocktake).filter(Stocktake.id == UUID(counts.there)).update({"status": "done"}, synchronize_session=False)
    db.commit()
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    assert staff.post(f"{API}/{counts.there}/complete").status_code == 404


# ---- what the page lists ---------------------------------------------------------------------------------------


def test_the_page_lists_their_counts_dates_and_differences_alone(counts, db, flask_app, switched_on):
    for count, item in ((counts.here, counts.mine), (counts.there, counts.theirs), (counts.whole, counts.mine)):
        assert _count(counts.admin, count, _line(counts.admin, count, item), "17").status_code == 200
    everyone = counts.admin.get(API).get_json()
    assert len(everyone["stocktakes"]) == 3 and len(everyone["open_variances"]) == 3
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    body = staff.get(API).get_json()
    assert [c["id"] for c in body["stocktakes"]] == [counts.here]
    assert [v["stocktake_id"] for v in body["open_variances"]] == [counts.here]
    assert [s["site_id"] for s in body["schedule"]["sites"]] == [str(counts.shed.id)]
    assert "Secret" not in str(body) and counts.bond.name not in str(body)


def test_an_empty_site_says_nothing_of_the_business_dates(counts, db, flask_app, switched_on):
    """With no count of its own to go by, it must not fall back to the last one anywhere."""
    empty = Site(org_id=counts.org_id, name="Empty shed", is_active=True, is_default=False)
    db.add(empty)
    db.query(Stocktake).filter(Stocktake.id == UUID(counts.there)).update({"status": "done"}, synchronize_session=False)
    db.commit()
    staff, _, _ = _staff(flask_app, counts.admin, empty)
    dates = staff.get(API).get_json()["schedule"]
    assert dates["sites"] == [] and dates["overdue"] is False
    assert {dates[k] for k in ("site_id", "site", "last_completed_on", "next_due")} == {None}


def test_the_stock_position_is_their_sites_alone(counts, db, flask_app, switched_on, monkeypatch):
    declared = {"period_start": "2026-08-01", "period_end": "2026-08-31", "declared_on": "2026-09-05"}
    declared |= {"reference": "SECRET-1", "measure": "9", "cost": "9", "nil": False}
    words = {"measure": "LAL", "cost": "duty", "declared_long": "lodged entries"}
    monkeypatch.setattr(stock_measures, "declared_periods", lambda *_: [declared])
    monkeypatch.setattr(stock_measures, "labels", lambda *_: words)
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    for shown, client in ((True, counts.admin), (False, staff)):
        as_json, as_csv = client.get(POSITION), client.get(f"{POSITION}?format=csv")
        assert (as_json.status_code, as_csv.status_code) == (200, 200)
        for response in (as_json, as_csv):
            said = response.get_data(as_text=True)
            assert "Shed gin" in said
            assert [word in said for word in ("Secret bond gin", counts.bond.name, "SECRET-1")] == [shown] * 3
        assert ("Lodged entries" in as_csv.get_data(as_text=True)) is shown


def test_the_stock_position_names_no_workflow(counts, db, flask_app, switched_on):
    process = counts.admin.post("/api/core/processes", json={"name": "Secret recipe"}).get_json()["id"]
    made = counts.admin.post("/api/core/executions", json={"process_id": process, "site_id": str(counts.shed.id)})
    db.execute(text("SELECT set_config('app.migration_mode','1',true)"))
    db.query(InventoryItem).filter(InventoryItem.id == counts.mine).update(
        {"source_execution_id": UUID(made.get_json()["id"])}, synchronize_session=False
    )
    db.commit()
    assert "Secret recipe" in counts.admin.get(POSITION).get_data(as_text=True)
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    (place,) = staff.get(POSITION).get_json()["places"]
    assert [(lot["process_id"], lot["process_name"]) for lot in place["lots"]] == [(None, None)]


def test_the_page_opens_from_their_stock(counts, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    assert 'href="/core/stocktake"' in staff.get("/core/inventory/view", headers=PAGE).get_data(as_text=True)
    page = staff.get("/core/stocktake", headers=PAGE).get_data(as_text=True)
    assert 'data-limited="1"' in page and 'data-can-manage="0"' in page
    assert 'data-limited="0"' in counts.admin.get("/core/stocktake", headers=PAGE).get_data(as_text=True)


# ---- what a difference can't do --------------------------------------------------------------------------------


def test_what_is_found_or_comes_back_moves_inside_their_site(counts, db, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    line = _line(staff, counts.here, counts.mine)
    (short,) = _count(staff, counts.here, line, "17").get_json()["lines"]
    assert short["place_ids"] == [str(counts.rack)]  # not the porch, across the boundary
    found = _resolve(staff, counts.here, line, "found_elsewhere", location_id=str(counts.rack))
    assert found.status_code == 200, found.get_json()
    (reason,) = found.get_json()["lines"][0]["resolutions"]
    assert (reason["place"], reason["dutiable"]) == ("Rack", False)
    assert _held(db, counts.mine) == 17
    again = _start(staff).get_json()["id"]
    line = _line(staff, again, counts.mine)
    assert _count(staff, again, line, "19").status_code == 200
    back = _resolve(staff, again, line, "returned", "2", location_id=str(counts.rack))
    assert back.status_code == 200, back.get_json()
    assert _held(db, counts.mine) == 19


def test_a_difference_goes_no_further_than_their_site_and_side(counts, db, flask_app, switched_on):
    """Another site's place, a made-up one and a write-off place get one answer, whatever the reason."""
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    line = _line(staff, counts.here, counts.mine)
    for counted, reason in (("17", "found_elsewhere"), ("17", "broken"), ("23", "returned"), ("23", "under_recorded")):
        body = _count(staff, counts.here, line, counted).get_json()
        assert {p["name"] for p in body["places"]} == {"Cool room", "Porch", "Rack"}
        before = _books(db, counts.org_id)
        for place in (counts.vault, uuid4()):
            refused = _resolve(staff, counts.here, line, reason, location_id=str(place))
            assert (refused.status_code, refused.get_json()) == (400, {"error": NOT_HERE})
        across = _resolve(staff, counts.here, line, reason, location_id=str(counts.porch))
        assert (across.status_code, across.get_json()) == (400, {"error": BOUNDARY})
        assert _books(db, counts.org_id) == before


def test_a_find_dated_before_the_licence_does_not_cross_it(counts, db, flask_app, switched_on, monkeypatch):
    """The day given and today must both allow it."""
    began = date.today() - timedelta(days=7)
    monkeypatch.setattr(site_places, "same_licence_places", lambda _s, _o, _site, _here, _there, on: on < began)
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    line = _line(staff, counts.here, counts.mine)
    assert _count(staff, counts.here, line, "17").status_code == 200
    more = {"location_id": str(counts.rack), "occurred_on": (began - timedelta(days=1)).isoformat()}
    assert _resolve(staff, counts.here, line, "found_elsewhere", **more).get_json() == {"error": BOUNDARY}
    monkeypatch.setattr(site_places, "same_licence_places", lambda _s, _o, _site, _here, _there, on: on >= began)
    assert _resolve(staff, counts.here, line, "found_elsewhere", **more).get_json() == {"error": BOUNDARY}


def test_a_place_with_the_same_name_elsewhere_changes_nothing_they_see(counts, db, flask_app, switched_on):
    """Labels tell places apart. One that said which Rack would say another site has a Rack."""
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    line = _line(staff, counts.here, counts.mine)
    assert _count(staff, counts.here, line, "17").status_code == 200
    assert _resolve(staff, counts.here, line, "found_elsewhere", location_id=str(counts.rack)).status_code == 200
    asked = (f"{API}/{counts.here}", API, POSITION)
    before = [staff.get(path).get_json() for path in asked]
    db.add_all([StockLocation(org_id=counts.org_id, name=n, site_id=counts.bond.id) for n in ("Rack", "Porch")])
    db.commit()
    assert [staff.get(path).get_json() for path in asked] == before
    assert f"Rack ({counts.shed.name})" in str(counts.admin.get(asked[0]).get_json())  # as it was for everyone else


@pytest.mark.parametrize(("counted", "reason"), [("17", "found_elsewhere"), ("23", "returned")])
def test_losing_the_permission_mid_request_moves_nothing(
    counts, db, flask_app, switched_on, monkeypatch, counted, reason
):
    """Let in, then an admin leaves them the same site but only looking."""
    from tests.test_staff_site_moves import _change_once_let_in

    staff, _, role = _staff(flask_app, counts.admin, counts.shed)
    line = _line(staff, counts.here, counts.mine)
    assert _count(staff, counts.here, line, counted).status_code == 200
    if reason == "returned":  # there has to be some there to come back
        moved = counts.admin.post(
            f"/api/core/inventory/{counts.mine}/move", json={"quantity": "5", "to_location_id": str(counts.rack)}
        )
        assert moved.status_code == 201, moved.get_json()
    before = _books(db, counts.org_id)

    def only_look(admin):
        admin.get(OrgRole, UUID(role["id"])).permissions = ["inventory.view"]

    _change_once_let_in(monkeypatch, db, counts.org_id, only_look)
    refused = _resolve(staff, counts.here, line, reason, location_id=str(counts.rack))
    assert refused.status_code == 404, refused.get_json()
    assert _books(db, counts.org_id) == before


# ---- roles, the switch and everyone else -----------------------------------------------------------------------


def test_a_role_that_only_looks_counts_nothing(counts, db, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed, permissions=["inventory.view"])
    line = _line(staff, counts.here, counts.mine)  # reading is theirs
    before = _books(db, counts.org_id)
    for refused in (
        _start(staff),
        _count(staff, counts.here, line, "1"),
        _resolve(staff, counts.here, line, "broken"),
        staff.post(f"{API}/{counts.here}/complete"),
    ):
        assert refused.status_code == 403
    assert _books(db, counts.org_id) == before


def test_someone_at_every_site_still_counts_anywhere_and_moves_what_they_find(counts, db):
    for count, item in ((counts.there, counts.theirs), (counts.whole, counts.mine)):
        assert _count(counts.admin, count, _line(counts.admin, count, item), "20").status_code == 200
    body = _count(counts.admin, counts.here, _line(counts.admin, counts.here, counts.mine), "17").get_json()
    assert {str(counts.rack), str(counts.porch)} <= {place["id"] for place in body["places"]}
    assert "place_ids" not in body["lines"][0]
    moved = _resolve(counts.admin, counts.here, body["lines"][0]["id"], "found_elsewhere", location_id=str(counts.rack))
    assert moved.status_code == 200, moved.get_json()
    assert _held(db, counts.mine) == 17


# ---- a site lost, archived or switched off ---------------------------------------------------------------------


@pytest.mark.parametrize("how", ["archived", "sites off"])
def test_a_closed_site_takes_no_more_counts(counts, db, flask_app, switched_on, how):
    staff, _, _ = _staff(flask_app, counts.admin, counts.shed)
    line = _line(staff, counts.here, counts.mine)
    if how == "archived":
        db.execute(text("UPDATE sites SET is_active=false WHERE id=:id"), {"id": counts.shed.id})
    else:
        db.execute(text("UPDATE organisations SET multiple_sites_enabled=false WHERE id=:id"), {"id": counts.org_id})
    db.commit()
    before = _books(db, counts.org_id)
    for refused in (
        _start(staff),
        _count(staff, counts.here, line, "1"),
        _resolve(staff, counts.here, line, "broken"),
        staff.post(f"{API}/{counts.here}/complete"),
    ):
        assert refused.status_code == 400 and refused.get_json()["error"], refused.get_json()
    assert _books(db, counts.org_id) == before
    assert staff.get(f"{API}/{counts.here}").status_code == 200  # what was counted can still be read


@pytest.mark.parametrize("action", ["start", "record"])
@pytest.mark.parametrize("change_first", [True, False])
def test_losing_a_site_and_counting_there_take_turns(counts, db, flask_app, switched_on, action, change_first):
    """The request read the person's sites before the change. Whichever takes the lock first finishes first, and
    a count that comes second sees the change."""
    _, person, role = _staff(flask_app, counts.admin, counts.shed)
    org_id, shed_id, bond_id, count_id = counts.org_id, counts.shed.id, counts.bond.id, UUID(counts.here)
    stale = load_staff_site_scope(db, org_id, UUID(person["id"]))
    assert stale.permits(shed_id)
    db.rollback()

    def change(session):
        lock_role_administration(session, org_id)
        replace_site_config(session, session.get(OrgRole, UUID(role["id"])), "selected", frozenset([bond_id]))
        session.flush()

    def write(session):
        if action == "record":
            return locked_own_count(session, stale, count_id) is not None
        try:
            return chosen_site(session, stale, shed_id) == shed_id
        except ValueError:
            return False

    with Session(db.bind) as first, Session(db.bind) as second, ThreadPoolExecutor(1) as pool:
        steps = (change, write) if change_first else (write, change)
        one = steps[0](first)
        pid = second.scalar(text("SELECT pg_backend_pid()"))

        def later():
            done = steps[1](second)
            second.commit()
            return done

        future = pool.submit(later)
        try:
            waited = _blocked(first, pid)
        finally:
            first.commit()
        two = future.result(timeout=10)
    assert waited
    assert (two if change_first else one) is (not change_first)


@pytest.mark.parametrize("action", ["start", "resolve"])
def test_all_sites_role_narrowed_after_middleware(counts, db, flask_app, switched_on, monkeypatch, action):
    from app.core.security import staff_site_policy
    from tests.test_custom_roles import _login
    from tests.test_staff_site_roles import _person, _role

    role = _role(counts.admin)
    person, email = _person(counts.admin, role["value"])
    staff = _login(flask_app, email)
    line = _line(counts.admin, counts.there, counts.theirs)
    assert _count(counts.admin, counts.there, line, "17").status_code == 200
    shed, bond = counts.shed.id, counts.bond.id
    before = _books(db, counts.org_id)

    def narrow_after_read(session, org_id, user_id):
        scope = load_staff_site_scope(session, org_id, user_id)
        assert scope.mode == "all" and str(user_id) == person["id"]
        with Session(db.bind) as admin:
            lock_role_administration(admin, org_id)
            replace_site_config(admin, admin.get(OrgRole, UUID(role["id"])), "selected", frozenset([shed]))
            admin.commit()
        return scope

    monkeypatch.setattr(staff_site_policy, "load_staff_site_scope", narrow_after_read)
    response = _start(staff, bond) if action == "start" else _resolve(staff, counts.there, line, "broken")
    assert response.status_code == 403
    assert _books(db, counts.org_id) == before
