"""Recording stock for someone limited to some sites (S2S-SITES-STAFF): add a delivery and correct a count, at their
own sites and nowhere else.

``SELECTED_SITE_ROLES_ACTIVE`` stays off in the code; these tests turn it on to prove what it would open."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.org_role import OrgRole
from app.core.db.models.user import User
from app.core.security.staff_site_roles import lock_role_administration, replace_site_config
from app.core.security.staff_site_scope import load_staff_site_scope
from app.features.inventory import site_recording
from tests.factories import InventoryItemFactory
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_custom_roles import _login, org  # noqa: F401
from tests.test_staff_site_roles import _person, _role
from tests.test_staff_site_stock import PAGE, _staff, switched_on, two_sites  # noqa: F401

STOCK = "/api/core/inventory"
CHOOSE = "Choose one of your sites."


def _delivery(**more):
    return {"name": "Coriander", "quantity": "5", "unit": "kg", "inventory_type": "raw_material", **more}


def _lots(db, org_id):
    db.expire_all()
    rows = db.query(InventoryItem.id, InventoryItem.site_id, InventoryItem.quantity, InventoryItem.name)
    return {row.id: tuple(row) for row in rows.filter(InventoryItem.org_id == org_id)}


def test_a_delivery_lands_at_the_site_they_chose(two_sites, db, flask_app, switched_on):
    o, admin, shed, bond, mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    body = _delivery(site_id=str(shed.id), supplier="Hill Farm", supplier_batch_number="C-1", expiry_date="2027-01-31")
    made = staff.post(STOCK, json=body)
    assert made.status_code == 201, made.get_json()
    lot = db.get(InventoryItem, UUID(made.get_json()["id"]))
    assert (lot.org_id, lot.site_id, lot.supplier, lot.supplier_batch_number) == (o.id, shed.id, "Hill Farm", "C-1")
    listed = {line["id"] for line in staff.get(STOCK).get_json()["inventory_items"]}
    assert listed == {str(mine.id), made.get_json()["id"]}


def test_with_one_site_it_need_not_be_said(two_sites, db, flask_app, switched_on):
    """Never the business's default site, which is what leaving it out means for everyone else."""
    _o, admin, shed, _bond, _mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    made = staff.post(STOCK, json=_delivery())
    assert made.status_code == 201
    assert db.get(InventoryItem, UUID(made.get_json()["id"])).site_id == shed.id


def test_with_two_sites_it_must_be_said(two_sites, db, flask_app, switched_on):
    o, admin, shed, bond, _mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed, bond)
    before = _lots(db, o.id)
    refused = staff.post(STOCK, json=_delivery())
    assert (refused.status_code, refused.get_json()["error"]) == (400, CHOOSE)
    assert _lots(db, o.id) == before


def test_no_delivery_to_a_site_that_is_not_theirs(two_sites, db, flask_app, switched_on):
    o, admin, shed, bond, _mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    before = _lots(db, o.id)
    answers = {
        (response.status_code, response.get_data(as_text=True))
        for response in (staff.post(STOCK, json=_delivery(site_id=str(site))) for site in (bond.id, uuid4()))
    }
    assert len(answers) == 1, "another site and one that doesn't exist must answer alike"
    ((status, said),) = answers
    assert status == 400 and CHOOSE in said
    assert _lots(db, o.id) == before


def test_a_barcode_neither_adds_to_nor_tells_of_another_sites_lot(two_sites, db, flask_app, switched_on):
    """A barcode is one lot across the business, so both answers below would name or change the bond store's lot."""
    o, admin, shed, bond, _mine, theirs = two_sites
    db.query(InventoryItem).filter(InventoryItem.id == theirs.id).update({"barcode": "9400"}, synchronize_session=False)
    db.commit()
    staff, _, _ = _staff(flask_app, admin, shed)
    before = _lots(db, o.id)
    answers = set()
    for barcode in ("9400", "unused"):
        for site in ({}, {"site_id": str(shed.id)}, {"site_id": str(bond.id)}):
            for name in ("Secret bond gin", "Coriander"):
                refused = staff.post(STOCK, json=_delivery(name=name, barcode=barcode, **site))
                answers.add((refused.status_code, refused.get_data(as_text=True)))
    assert len(answers) == 1 and next(iter(answers))[0] == 400
    assert _lots(db, o.id) == before


@pytest.mark.parametrize(
    "more",
    [
        {"source_execution_id": str(uuid4())},
        {"source_execution_step_id": str(uuid4())},
        {"source_output_id": str(uuid4())},
        {"metadata": {"producing_process_name": "Gin"}},
        {"untracked": True, "notes": "Found it"},
        {"inventory_type": "final_product"},
        {"inventory_type": "work_in_progress"},
        {"total_paid": "0"},
        {"total_paid": "45.00"},
        {"paid_for_choice_id": str(uuid4())},
        {"purchase_line_id": str(uuid4())},
    ],
    ids=lambda more: "-".join(more),
)
def test_only_a_plain_delivery_can_be_added(two_sites, db, flask_app, switched_on, more):
    o, admin, shed, _bond, _mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    before = _lots(db, o.id)
    refused = staff.post(STOCK, json=_delivery(site_id=str(shed.id), **more))
    assert refused.status_code == 400
    assert refused.get_json()["error"] == "Your role can only add deliveries of raw materials."
    assert _lots(db, o.id) == before


def test_blank_optional_fields_are_no_reason_to_refuse(two_sites, flask_app, switched_on):
    """What the form sends when nothing was typed."""
    _o, admin, shed, _bond, _mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    blank = dict.fromkeys(("supplier", "purchase_date", "supplier_batch_number", "expiry_date", "barcode"))
    assert staff.post(STOCK, json=_delivery(untracked=False, source_output_id="", **blank)).status_code == 201


def test_an_archived_site_takes_no_more_records(two_sites, db, flask_app, switched_on):
    o, admin, shed, _bond, mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    shed.is_active = False
    db.commit()
    before = _lots(db, o.id)
    assert staff.post(STOCK, json=_delivery(site_id=str(shed.id))).status_code == 400
    assert staff.post(f"{STOCK}/{mine.id}/adjust", json={"new_quantity": "1"}).status_code == 400
    assert _lots(db, o.id) == before


def test_they_correct_the_count_of_a_lot_at_their_site(two_sites, db, flask_app, switched_on):
    o, admin, shed, _bond, mine, theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    before = _lots(db, o.id)
    count = {"new_quantity": "7", "quantity_seen": str(before[mine.id][2]), "unit_seen": mine.unit}
    done = staff.post(f"{STOCK}/{mine.id}/adjust", json=count)
    assert done.status_code == 200 and set(done.get_json()) == {"id", "quantity", "unit"}
    after = _lots(db, o.id)
    assert after[mine.id][2] == 7 and after[theirs.id] == before[theirs.id]


def test_a_lot_anywhere_else_is_as_if_it_did_not_exist(two_sites, db, flask_app, switched_on):
    from tests.factories import OrganisationFactory

    o, admin, shed, _bond, _mine, theirs = two_sites
    nowhere = InventoryItemFactory(org_id=o.id, site_id=shed.id, name="Old lot")
    stranger = OrganisationFactory()
    foreign = InventoryItemFactory(org_id=stranger.id, name="Someone else's")
    db.commit()
    ids = (theirs.id, nowhere.id, foreign.id, uuid4())
    db.query(InventoryItem).filter(InventoryItem.id == nowhere.id).update({"site_id": None}, synchronize_session=False)
    db.commit()
    staff, _, _ = _staff(flask_app, admin, shed)
    before, before_foreign = _lots(db, o.id), _lots(db, stranger.id)
    answers = set()
    for item_id in ids:
        # The second is a count a real lot might refuse for its own reasons.
        for quantity in ("7", "0.3333"):
            refused = staff.post(f"{STOCK}/{item_id}/adjust", json={"new_quantity": quantity})
            answers.add((refused.status_code, refused.get_data(as_text=True)))
    assert len(answers) == 1 and next(iter(answers))[0] == 404
    assert _lots(db, o.id) == before and _lots(db, stranger.id) == before_foreign
    db.query(InventoryItem).filter(InventoryItem.org_id == stranger.id).delete(synchronize_session=False)
    db.commit()


def test_a_role_that_only_looks_records_nothing(two_sites, db, flask_app, switched_on):
    o, admin, shed, _bond, mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed, permissions=["inventory.view"])
    before = _lots(db, o.id)
    assert staff.get("/core/inventory/add/manual", headers=PAGE).status_code in (302, 403)
    assert staff.post(STOCK, json=_delivery(site_id=str(shed.id))).status_code == 403
    assert staff.post(f"{STOCK}/{mine.id}/adjust", json={"new_quantity": "1"}).status_code == 403
    assert _lots(db, o.id) == before


def test_the_add_page_leaves_out_what_they_cannot_record(two_sites, flask_app, switched_on):
    _o, admin, shed, bond, _mine, _theirs = two_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    page = staff.get("/core/inventory/add/manual", headers=PAGE).get_data(as_text=True)
    assert "Enter a delivery that arrived at your site." in page and bond.name not in page
    # The trail skips the page of ways to add, which they can't open.
    assert 'href="/core/inventory/add"' not in page and 'data-nav-back="/core/inventory/view"' in page
    everyone = admin.get("/core/inventory/add/manual", headers=PAGE).get_data(as_text=True)
    for asks_about_cost in ("totalPaidField(", "paidForField("):
        assert asks_about_cost not in page and asks_about_cost in everyone


def test_everyone_else_records_as_before(two_sites, db, flask_app, switched_on):
    """Someone at every site: a barcode still adds to its lot, and any site or lot is theirs."""
    _o, admin, shed, bond, mine, theirs = two_sites
    _, email = _person(admin, "member")
    staff = _login(flask_app, email)
    first = staff.post(STOCK, json=_delivery(site_id=str(bond.id), barcode="77"))
    again = staff.post(STOCK, json=_delivery(site_id=str(bond.id), barcode="77"))
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.get_json()["id"] == first.get_json()["id"]
    assert staff.post(STOCK, json=_delivery(site_id=str(shed.id), barcode="77")).status_code == 400
    for lot in (mine, theirs):
        count = {"new_quantity": "3", "quantity_seen": str(lot.quantity), "unit_seen": lot.unit}
        assert staff.post(f"{STOCK}/{lot.id}/adjust", json=count).status_code == 200


# ---- a role changed at the same moment -------------------------------------------------------------------------


def _blocked(session, pid):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        if session.scalar(text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": pid}):
            return True
        sleep(0.01)
    return False


def _record(session, scope, shed_id, lot_id, action):
    if action == "count":
        return site_recording.own_lot(session, scope, lot_id) is not None
    from app.features.inventory.inventory_payloads import CreateInventoryInput

    payload = CreateInventoryInput(name="Coriander", quantity=Decimal(5), unit="kg", site_id=shed_id)
    try:
        return site_recording.delivery_site(session, scope, payload) == shed_id
    except ValueError as refused:
        assert str(refused) == CHOOSE
        return False


@pytest.mark.parametrize("action", ["count", "delivery"])
@pytest.mark.parametrize("change_first", [True, False])
def test_losing_a_site_and_recording_there_take_turns(two_sites, db, flask_app, switched_on, action, change_first):
    """The request read the person's sites before the change. Whichever takes the lock first finishes first, and
    a record that comes second sees the change."""
    o, admin, shed, bond, mine, _theirs = two_sites
    _, person, role = _staff(flask_app, admin, shed)
    org_id, shed_id, bond_id, lot_id = o.id, shed.id, bond.id, mine.id
    role_id = UUID(role["id"])
    stale = load_staff_site_scope(db, org_id, UUID(person["id"]))
    assert stale.permits(shed_id)
    db.rollback()

    def change(session):
        lock_role_administration(session, org_id)
        replace_site_config(session, session.get(OrgRole, role_id), "selected", frozenset([bond_id]))
        session.flush()

    def record(session):
        return _record(session, stale, shed_id, lot_id, action)

    with Session(db.bind) as first, Session(db.bind) as second, ThreadPoolExecutor(1) as pool:
        steps = (change, record) if change_first else (record, change)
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


# ---- a role with no sites --------------------------------------------------------------------------------------


@pytest.fixture
def no_sites(two_sites, db, flask_app):
    _o, admin, *_ = two_sites
    role = _role(admin, site_access_mode="selected", site_ids=[])
    person, email = _person(admin, "member")
    db.query(User).filter(User.id == UUID(person["id"])).update(
        {User.custom_role_id: UUID(role["id"])}, synchronize_session=False
    )
    db.commit()
    return _login(flask_app, email)


def test_a_role_with_no_sites_gets_a_page_that_says_so(no_sites, switched_on):
    for path in ("/core/dashboard", "/core/inventory/view", "/core/settings", "/core/people"):
        page = no_sites.get(path, headers=PAGE)
        assert page.status_code == 403 and "Your role has no sites yet" in page.get_data(as_text=True), path
    for method, path in (("get", STOCK), ("post", STOCK), ("get", "/auth/me"), ("get", "/api/core/sites/choices")):
        refused = getattr(no_sites, method)(path, headers=PAGE if path.startswith("/api/") else {"Accept": "*/*"})
        assert refused.status_code == 403 and refused.get_json()["code"] == "site_scope_invalid", path
        assert "no sites" in refused.get_json()["error"]
    # A link followed inside the app swaps part of the page; it must load the whole page instead of doing nothing.
    inside = no_sites.get("/core/inventory/view", headers={"Accept": "*/*", "HX-Boosted": "true"})
    assert inside.status_code == 403 and inside.headers["HX-Refresh"] == "true"
    assert no_sites.post("/auth/logout").status_code == 200
    assert no_sites.get("/core/inventory/view", headers=PAGE).status_code in (302, 401)


def test_with_the_gate_off_the_page_is_not_there(no_sites):
    refused = no_sites.get("/core/inventory/view", headers=PAGE)
    assert refused.status_code == 403 and "no sites" not in refused.get_data(as_text=True)


def test_another_fault_in_a_role_is_not_blamed_on_its_sites(two_sites, db, flask_app, switched_on):
    _o, admin, shed, _bond, _mine, _theirs = two_sites
    staff, _, role = _staff(flask_app, admin, shed)
    db.execute(text("UPDATE org_roles SET base_role='production' WHERE id=:id"), {"id": UUID(role["id"])})
    db.commit()
    refused = staff.get("/core/inventory/view", headers=PAGE)
    assert refused.status_code == 403 and refused.get_json()["code"] == "site_scope_invalid"
