"""Moving stock between places at one site, for someone limited to some sites (S2S-SITES-STAFF): around their own
site, never across the licensed area's boundary, and with no word of what is anywhere else.

``SELECTED_SITE_ROLES_ACTIVE`` stays off in the code; these tests turn it on to prove what it would open."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.org_role import OrgRole
from app.core.db.models.site import Site
from app.core.db.models.stock_location import STOCKTAKE_LOSS, StockLocation, StockTransfer
from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
from app.core.security import access_policy
from app.core.security.staff_site_roles import lock_role_administration, replace_site_config
from app.features.compliant.models.compliance_profile import ComplianceProfile
from app.features.compliant.models.customs_premises import CustomsCoverage, CustomsLicence
from app.features.compliant.modules.nz_alcohol import premises
from app.features.inventory.site_places import BOUNDARY, NOT_HERE
from tests.at_once import at_once
from tests.factories import InventoryItemFactory, OrganisationFactory
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_custom_roles import _login, org  # noqa: F401
from tests.test_customs_premises import coverage_data, licence_data
from tests.test_staff_site_roles import _person, _role
from tests.test_staff_site_stock import _staff, switched_on, two_sites  # noqa: F401

TODAY = date.today()


@pytest.fixture
def places(two_sites, db):
    """The shed: its main area and rack are inside the licensed area, its porch and yard outside. Twenty bottles in
    the main area and twenty on the porch. The bond store has a vault inside its own."""
    o, admin, shed, bond, _mine, _theirs = two_sites

    def place(name, site, inside, **more):
        row = StockLocation(org_id=o.id, name=name, site_id=site.id, inside_licensed_area=inside, **more)
        db.add(row)
        db.flush()
        return row.id

    where = {
        "rack": place("Rack", shed, True),
        "porch": place("Porch", shed, False),
        "yard": place("Yard", shed, False),
        "vault": place("Secret vault", bond, True),
        "gone": place("Unaccounted loss", shed, False, system_kind=STOCKTAKE_LOSS),
    }
    lot = {"org_id": o.id, "inventory_type": "final_product", "quantity": "20", "unit": "bottles"}
    inside = InventoryItemFactory(site_id=shed.id, name="Shed gin", supplier_batch_number="SG-1", **lot)
    outside = InventoryItemFactory(site_id=shed.id, name="Porch gin", location_id=where["porch"], **lot)
    theirs = InventoryItemFactory(site_id=bond.id, name="Secret bond gin", **lot)
    db.commit()
    yield SimpleNamespace(
        org_id=o.id, admin=admin, shed=shed, bond=bond, inside=inside.id, outside=outside.id, theirs=theirs.id, **where
    )
    db.rollback()
    db.execute(text("SELECT set_config('app.migration_mode','1',true)"))
    for model in (InventoryMovement, StockTransfer, CustomsCoverage, CustomsLicence, ComplianceProfile):
        db.query(model).filter(model.org_id == o.id).delete(synchronize_session=False)
    db.commit()


def _move(client, item_id, to, quantity="5", **more):
    body = {"quantity": quantity, "to_location_id": str(to) if to else None, **more}
    return client.post(f"/api/core/inventory/{item_id}/move", json=body)


def _lots(db, org_id):
    """Every lot: what a refusal must leave alone."""
    db.rollback()
    db.expire_all()
    of = db.query(InventoryItem.id, InventoryItem.site_id, InventoryItem.location_id, InventoryItem.quantity)
    return {tuple(row) for row in of.filter(InventoryItem.org_id == org_id)}


def _refused(response, status, words):
    assert (response.status_code, response.get_json()) == (status, {"error": words})


def _licence(db, places, number, *location_ids, since="2026-01-01"):
    licence = premises.add_licence(db, places.org_id, licence_data(number=number))
    db.flush()
    for location_id in location_ids:
        more = {"location_id": str(location_id) if location_id else None, "valid_from": since}
        premises.add_coverage(db, places.org_id, coverage_data(licence, places.shed, **more))
    db.commit()


@pytest.fixture
def register(places, db):
    """With the alcohol module on, the Customs register says what is licensed, not each place's flag."""
    db.add(ComplianceProfile(org_id=places.org_id, enabled=True, industry_module="nz_alcohol"))
    db.commit()


def _change_once_let_in(monkeypatch, db, org_id, change):
    """Make ``change`` on another connection straight after the next request passes the last check before its route."""
    let_in, changed = access_policy.allows, []

    def allows(user, endpoint, method):
        allowed = let_in(user, endpoint, method)
        if allowed and not changed:
            changed.append(endpoint)
            with Session(db.bind) as admin:
                lock_role_administration(admin, org_id)
                change(admin)
                admin.commit()
        return allowed

    monkeypatch.setattr(access_policy, "allows", allows)


# ---- around their own site -------------------------------------------------------------------------------------


@pytest.mark.parametrize(("lot", "to"), [("inside", "rack"), ("outside", "yard")])
def test_they_move_stock_on_one_side_of_the_boundary_and_back(places, db, flask_app, switched_on, lot, to):
    staff, _, _ = _staff(flask_app, places.admin, places.shed)
    source, there = getattr(places, lot), getattr(places, to)
    home = db.query(InventoryItem.location_id).filter(InventoryItem.id == source).scalar()
    moved = _move(staff, source, there)
    assert moved.status_code == 201, moved.get_json()
    assert (moved.get_json()["direction"], moved.get_json()["excise_removal"]) == ("internal", False)
    new = UUID(moved.get_json()["moved_item_id"])
    assert {(source, places.shed.id, home, Decimal(15)), (new, places.shed.id, there, Decimal(5))} <= _lots(
        db, places.org_id
    )
    assert _move(staff, new, home).status_code == 201


def test_they_do_not_move_more_than_there_is(places, db, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, places.admin, places.shed)
    before = _lots(db, places.org_id)
    assert _move(staff, places.inside, places.rack, "21").status_code == 400
    assert _lots(db, places.org_id) == before


@pytest.mark.parametrize("roles", ["on", "off"])
@pytest.mark.parametrize("staff_first", [True, False])
@pytest.mark.parametrize("main_first", [True, False])
def test_two_people_moving_a_batch_back_at_once_both_succeed(
    places, db, flask_app, request, roles, staff_first, main_first
):
    """With roles on, one is limited to this site; with them off, both work everywhere. Each request stops after its
    first batch lock until the other waits for it. ``main_first``: which of the two batches has the lower id."""
    if roles == "on":
        request.getfixturevalue("switched_on")
        other, _, _ = _staff(flask_app, places.admin, places.shed)
    else:
        _, email = _person(places.admin, "admin")
        other = _login(flask_app, email)
    for number in range(60):
        main = InventoryItemFactory(
            org_id=places.org_id,
            site_id=places.shed.id,
            name="Batch gin",
            supplier_batch_number=f"BG-{number}",
            inventory_type="final_product",
            quantity="13",
            unit="bottles",
        ).id
        db.commit()
        rack = UUID(_move(places.admin, main, places.rack, "3").get_json()["moved_item_id"])
        if (main < rack) == main_first:
            break
    else:
        pytest.fail("no batch had its ids in that order")

    pair = [other, places.admin] if staff_first else [places.admin, other]
    answers = at_once(db, *(lambda who=who: _move(who, rack, None, "1") for who in pair))
    assert [a.status_code for a in answers] == [201, 201], [a.get_json() for a in answers]
    left = {row[0]: row[3] for row in _lots(db, places.org_id)}
    assert (left[main], left[rack]) == (12, 1)


# ---- the boundary ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("plan", ["paid", "lapsed"])
def test_nothing_crosses_the_boundary_either_way(places, db, flask_app, switched_on, plan):
    """With the plan lapsed, the default site is the one still working, and there someone at every site records a
    crossing in one step. They still may not."""
    staff, _, _ = _staff(flask_app, places.admin, places.shed)
    if plan == "lapsed":
        of_org = db.query(Site).filter(Site.org_id == places.org_id)
        of_org.update({"is_default": False}, synchronize_session=False)
        of_org.filter(Site.id == places.shed.id).update({"is_default": True}, synchronize_session=False)
        assert FeatureSubscriptionRepository(db).revoke(places.org_id, "multi_site")
        db.commit()
    before = _lots(db, places.org_id)
    _refused(_move(staff, places.inside, places.porch), 400, BOUNDARY)
    _refused(_move(staff, places.outside, places.rack), 400, BOUNDARY)
    _refused(_move(staff, places.outside, None), 400, BOUNDARY)
    assert _lots(db, places.org_id) == before
    crossed = _move(places.admin, places.inside, places.porch)
    assert crossed.status_code == (201 if plan == "lapsed" else 400), crossed.get_json()


def test_the_register_decides_when_there_is_one(places, register, db, flask_app, switched_on):
    """It licenses the porch and not the rack, whatever their flags say."""
    _licence(db, places, "CCA-1", None, places.porch)
    staff, _, _ = _staff(flask_app, places.admin, places.shed)
    _refused(_move(staff, places.inside, places.rack), 400, BOUNDARY)
    assert _move(staff, places.inside, places.porch).status_code == 201


def test_two_licences_at_one_site_are_two_areas(places, register, db, flask_app, switched_on):
    """Each has its own excise entry, so stock doesn't go from one to the other in their hands."""
    _licence(db, places, "CCA-1", None)
    _licence(db, places, "CCA-2", places.rack)
    staff, _, _ = _staff(flask_app, places.admin, places.shed)
    before = _lots(db, places.org_id)
    _refused(_move(staff, places.inside, places.rack), 400, BOUNDARY)
    assert _lots(db, places.org_id) == before


def test_another_date_is_no_way_round(places, register, db, flask_app, switched_on):
    """The rack was licensed last week. Before that neither place was, or only the main area was."""
    last_week = (TODAY - timedelta(days=7)).isoformat()
    earlier = (TODAY - timedelta(days=30)).isoformat()
    _licence(db, places, "CCA-1", places.rack, since=last_week)
    staff, _, _ = _staff(flask_app, places.admin, places.shed)
    before = _lots(db, places.org_id)
    _refused(_move(staff, places.inside, places.rack, occurred_on=earlier), 400, BOUNDARY)
    assert _lots(db, places.org_id) == before
    premises.add_coverage(
        db,
        places.org_id,
        coverage_data(db.query(CustomsLicence).filter_by(org_id=places.org_id).one(), places.shed),
    )
    db.commit()
    _refused(_move(staff, places.inside, places.rack, occurred_on=earlier), 400, BOUNDARY)
    assert _move(staff, places.inside, places.rack).status_code == 201


# ---- anywhere else ---------------------------------------------------------------------------------------------


def test_another_sites_lot_is_as_if_it_did_not_exist(places, db, flask_app, switched_on):
    stranger = OrganisationFactory()
    foreign = InventoryItemFactory(org_id=stranger.id, name="Someone else's").id
    nowhere = InventoryItemFactory(org_id=places.org_id, site_id=places.shed.id, name="Old lot").id
    db.commit()
    db.query(InventoryItem).filter(InventoryItem.id == nowhere).update({"site_id": None}, synchronize_session=False)
    db.commit()
    staff, _, _ = _staff(flask_app, places.admin, places.shed)
    before = _lots(db, places.org_id)
    for to in (places.vault, places.rack, None, uuid4()):
        answers = [_move(staff, item, to) for item in (places.theirs, nowhere, foreign, uuid4())]
        assert {(r.status_code, r.get_data()) for r in answers} == {(404, answers[-1].get_data())}
        _refused(answers[0], 404, "Stock not found")
    assert _lots(db, places.org_id) == before


def test_another_sites_place_is_as_if_it_did_not_exist(places, db, flask_app, switched_on):
    """Nor is a stocktake's write-off place somewhere to put stock."""
    staff, _, _ = _staff(flask_app, places.admin, places.shed)
    before = _lots(db, places.org_id)
    for to in (places.vault, places.gone, uuid4()):
        for lot in (places.inside, places.outside):
            _refused(_move(staff, lot, to), 400, NOT_HERE)
    assert _lots(db, places.org_id) == before


# ---- roles, the switch and everyone else -----------------------------------------------------------------------


def test_a_role_that_only_looks_moves_nothing(places, db, flask_app, switched_on):
    staff, _, _ = _staff(flask_app, places.admin, places.shed, permissions=["inventory.view"])
    before = _lots(db, places.org_id)
    assert _move(staff, places.inside, places.rack).status_code == 403
    assert _lots(db, places.org_id) == before


def test_with_the_switch_off_they_move_nothing(places, db, flask_app, monkeypatch, request):
    request.getfixturevalue("switched_on")
    staff, _, _ = _staff(flask_app, places.admin, places.shed)
    monkeypatch.undo()
    before = _lots(db, places.org_id)
    assert _move(staff, places.inside, places.rack).status_code == 403
    assert _lots(db, places.org_id) == before


@pytest.mark.parametrize("how", ["archived", "sites off"])
def test_a_closed_site_takes_no_moves(places, db, flask_app, switched_on, how):
    staff, _, _ = _staff(flask_app, places.admin, places.shed)
    if how == "archived":
        db.execute(text("UPDATE sites SET is_active=false WHERE id=:id"), {"id": places.shed.id})
    else:
        db.execute(text("UPDATE organisations SET multiple_sites_enabled=false WHERE id=:id"), {"id": places.org_id})
    db.commit()
    before = _lots(db, places.org_id)
    refused = _move(staff, places.inside, places.rack)
    assert refused.status_code == 400 and refused.get_json()["error"]
    assert _lots(db, places.org_id) == before


@pytest.mark.parametrize("change", ["sites", "permission"])
@pytest.mark.parametrize("began", ["selected", "all"])
def test_a_role_changed_mid_request_moves_nothing(places, db, flask_app, switched_on, monkeypatch, began, change):
    """The request was let in, then an admin left them the bond store alone, or the same sites but only looking."""
    if began == "selected":
        staff, _, role = _staff(flask_app, places.admin, places.shed)
    else:
        role = _role(places.admin)
        _, email = _person(places.admin, role["value"])
        staff = _login(flask_app, email)
    bond = places.bond.id
    before = _lots(db, places.org_id)

    def change_role(admin):
        held = admin.get(OrgRole, UUID(role["id"]))
        if change == "sites":
            replace_site_config(admin, held, "selected", frozenset([bond]))
        else:
            held.permissions = ["inventory.view"]

    _change_once_let_in(monkeypatch, db, places.org_id, change_role)
    assert _move(staff, places.inside, places.rack).status_code == (404 if began == "selected" else 403)
    assert _lots(db, places.org_id) == before


@pytest.mark.parametrize("switch", ["on", "off"])
def test_someone_at_every_site_moves_as_before(places, db, request, switch):
    if switch == "on":
        request.getfixturevalue("switched_on")
    assert _move(places.admin, places.inside, places.rack).status_code == 201
    assert _move(places.admin, places.theirs, places.vault).status_code == 201
    dispatch = "requires a recorded dispatch and receipt"
    for lot, to, words in (
        (places.inside, places.porch, f"Moving into or out of the licensed area {dispatch}"),
        (places.inside, places.vault, f"Moving between sites {dispatch}"),
        (uuid4(), places.rack, "Stock not found"),
    ):
        _refused(_move(places.admin, lot, to), 400, words)
