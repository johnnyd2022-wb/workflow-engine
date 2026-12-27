"""Moving stock between sites for someone limited to some sites (S2S-SITES-STAFF): they send from their own sites,
receive at their own sites, and see little of the other end.

``SELECTED_SITE_ROLES_ACTIVE`` stays off in the code; these tests turn it on to prove what it would open."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.org_role import OrgRole
from app.core.db.models.site import Site
from app.core.db.models.site_transfer import SiteStockReceipt, SiteStockTransfer
from app.core.db.models.stock_location import StockLocation
from app.core.domain.inventory_quantity_guard import InventoryQuantityWriteReason, allow_inventory_quantity_write
from app.core.security.staff_site_roles import lock_role_administration, replace_site_config
from app.core.security.staff_site_scope import load_staff_site_scope
from app.features.compliant.models.compliance_profile import ComplianceProfile
from app.features.site_transfers import service
from tests.factories import InventoryItemFactory, OrganisationFactory
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_custom_roles import _login, org  # noqa: F401
from tests.test_site_transfers import permit
from tests.test_staff_site_recording import _blocked
from tests.test_staff_site_roles import _person
from tests.test_staff_site_stock import PAGE, _staff, switched_on, two_sites  # noqa: F401

API = "/api/core/site-transfers"
UNKNOWN = "Transfer not found"


@pytest.fixture
def three_sites(two_sites, db):
    """The shed and the bond store, plus a cellar door that has nothing to do with either's deliveries."""
    o, admin, shed, bond, mine, theirs = two_sites
    cellar = Site(org_id=o.id, name=f"C-{uuid4()}")
    vault = StockLocation(org_id=o.id, name="Secret vault", site_id=bond.id)
    db.add_all([cellar, vault])
    for site, address in ((shed, "1 Shed Lane"), (bond, "2 Secret Road")):
        db.query(Site).filter(Site.id == site.id).update({"address": address}, synchronize_session=False)
    with allow_inventory_quantity_write(InventoryQuantityWriteReason.OPENING_BALANCE):
        mine.quantity = theirs.quantity = 20
        db.commit()
    yield o, admin, shed, bond, cellar, mine, theirs, vault
    db.rollback()
    db.execute(text("SELECT set_config('app.migration_mode','1',true)"))  # receipts are otherwise immutable
    db.execute(
        text("UPDATE inventory_items SET supplier_batch_number=NULL, transfer_receipt_id=NULL WHERE org_id=:o"),
        {"o": o.id},
    )
    for model in (InventoryMovement, SiteStockReceipt, SiteStockTransfer, ComplianceProfile):
        db.query(model).filter(model.org_id == o.id).delete(synchronize_session=False)
    db.commit()


def _send(client, item, site, quantity="5", key=None, **more):
    body = {
        "source_item_id": str(getattr(item, "id", item)),
        "destination_site_id": str(getattr(site, "id", site)),
        "quantity": quantity,
        "carrier": "Van",
        "consignment_reference": "MV-1",
        **more,
    }
    return client.post(API, json=body, headers={"Idempotency-Key": key or str(uuid4())})


def _sent(client, item, site, **more):
    response = _send(client, item, site, **more)
    assert response.status_code == 201, response.get_json()
    return response.get_json()["transfer"]


def _receive(client, transfer_id, quantity="5", key=None, **more):
    return client.post(
        f"{API}/{transfer_id}/receipts",
        json={"quantity": quantity, **more},
        headers={"Idempotency-Key": key or str(uuid4())},
    )


def _books(db, org_id):
    """Every lot and every transfer: what a refusal must leave alone."""
    db.expire_all()
    lots = db.query(InventoryItem.id, InventoryItem.site_id, InventoryItem.quantity)
    moves = db.query(SiteStockTransfer.id, SiteStockTransfer.received_quantity, SiteStockTransfer.loss_quantity)
    return (
        {tuple(row) for row in lots.filter(InventoryItem.org_id == org_id)},
        {tuple(row) for row in moves.filter(SiteStockTransfer.org_id == org_id)},
    )


def _answers(responses):
    return {(response.status_code, response.get_data(as_text=True)) for response in responses}


def test_they_send_from_their_site_and_someone_receives_at_the_other(three_sites, db, flask_app, switched_on):
    o, admin, shed, bond, _cellar, mine, _theirs, _vault = three_sites
    sender, _, _ = _staff(flask_app, admin, shed)
    receiver, _, _ = _staff(flask_app, admin, bond)
    moved = _sent(sender, mine, bond)
    assert (moved["can_receive"], moved["can_record_extra"]) == (False, False)
    assert sender.get(API + "?scan=MV-1").get_json()["transfers"] == []
    assert [t["id"] for t in receiver.get(API + "?scan=MV-1").get_json()["transfers"]] == [moved["id"]]
    (coming,) = receiver.get(API).get_json()["transfers"]
    assert (coming["id"], coming["can_receive"], coming["can_record_extra"]) == (moved["id"], True, False)
    assert _receive(receiver, moved["id"], "3").status_code == 201
    assert _receive(
        receiver, moved["id"], "0", short_quantity="2", confirm_loss=True, loss_reason="Fell off"
    ).status_code
    lots, moves = _books(db, o.id)
    assert (mine.id, shed.id, Decimal(15)) in lots
    assert [lot[2] for lot in lots if lot[1] == bond.id and lot[2] == 3] == [3]
    assert moves == {(UUID(moved["id"]), Decimal(3), Decimal(2))}
    arrived = {line["name"] for line in receiver.get("/api/core/inventory").get_json()["inventory_items"]}
    assert mine.name in arrived


def test_nobody_sends_another_sites_stock(three_sites, db, flask_app, switched_on):
    o, admin, shed, bond, cellar, mine, theirs, _vault = three_sites
    nowhere = InventoryItemFactory(org_id=o.id, site_id=shed.id, name="Old lot")
    stranger = OrganisationFactory()
    foreign = InventoryItemFactory(org_id=stranger.id, name="Someone else's")
    db.commit()
    ids = [theirs.id, nowhere.id, foreign.id, uuid4()]
    db.query(InventoryItem).filter(InventoryItem.id == nowhere.id).update({"site_id": None}, synchronize_session=False)
    db.commit()
    staff, _, _ = _staff(flask_app, admin, shed)
    before = _books(db, o.id)
    answers = _answers(
        _send(staff, item, site, quantity=quantity)
        for item in ids
        for site in (shed, bond, cellar, uuid4())
        for quantity in ("5", "9999", "0")  # too much, or nothing, would be said of a lot they could send
    )
    assert len(answers) == 1
    ((status, said),) = answers
    assert status == 404 and "Source stock not found" in said
    assert _books(db, o.id) == before
    db.query(InventoryItem).filter(InventoryItem.org_id == stranger.id).delete(synchronize_session=False)
    db.commit()


def test_where_it_goes_inside_the_other_site_is_not_theirs_to_say(three_sites, db, flask_app, switched_on):
    o, admin, shed, bond, _cellar, mine, _theirs, vault = three_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    before = _books(db, o.id)
    answers = _answers(_send(staff, mine, bond, destination_location_id=str(place)) for place in (vault.id, uuid4()))
    assert len(answers) == 1 and next(iter(answers))[0] == 400
    assert _books(db, o.id) == before
    both, _, _ = _staff(flask_app, admin, shed, bond)
    assert _send(both, mine, bond, destination_location_id=str(vault.id)).status_code == 201


def test_a_transfer_is_not_a_way_to_move_stock_within_a_site(three_sites, db, flask_app, switched_on):
    """That move is blocked for them (``stock_locations.move_stock``): it can take stock out of a licensed area."""
    o, admin, _shed, bond, _cellar, _mine, theirs, vault = three_sites
    shelf = StockLocation(org_id=o.id, name="Shelf", site_id=bond.id)
    db.add(shelf)
    db.flush()
    db.query(InventoryItem).filter(InventoryItem.id == theirs.id).update(
        {"location_id": vault.id}, synchronize_session=False
    )
    db.commit()
    staff, _, _ = _staff(flask_app, admin, bond)
    before = _books(db, o.id)
    for area in ({"destination_location_id": str(shelf.id)}, {}):  # another area, then the site itself
        refused = _send(staff, theirs, bond, **area)
        assert (refused.status_code, refused.get_json()["error"]) == (400, "Choose another site to send it to")
    assert _books(db, o.id) == before
    everywhere = _login(flask_app, _person(admin, "member")[1])
    for area in ({"destination_location_id": str(shelf.id)}, {}):
        assert _send(everywhere, theirs, bond, **area).status_code == 201


def test_a_delivery_between_other_sites_is_as_if_it_did_not_exist(three_sites, db, flask_app, switched_on):
    o, admin, shed, bond, cellar, mine, _theirs, _vault = three_sites
    hidden = _sent(admin, mine, bond)["id"]
    staff, _, _ = _staff(flask_app, admin, cellar)
    before = _books(db, o.id)
    assert staff.get(API).get_json()["transfers"] == []
    for ask in (
        lambda i: staff.get(f"{API}/{i}"),
        lambda i: staff.get(f"/core/site-transfers/{i}/docket", headers=PAGE),
        lambda i: _receive(staff, i),
        lambda i: _receive(staff, i, "9999"),
        lambda i: _receive(staff, i, "9", confirm_extra=True, extra_reason="Miscounted"),
        lambda i: _receive(staff, i, nonsense=1),
    ):
        answers = _answers([ask(hidden), ask(uuid4())])
        assert len(answers) == 1, answers
        assert next(iter(answers))[0] == 404 and UNKNOWN in next(iter(answers))[1]
    assert _books(db, o.id) == before


def test_what_each_end_sees_of_the_other(three_sites, db, flask_app, switched_on):
    """The other site's name, the lot, and the delivery's quantities and docket details."""
    _o, admin, shed, bond, _cellar, mine, _theirs, vault = three_sites
    moved = _sent(admin, mine, bond, destination_location_id=str(vault.id))["id"]
    lost = {"short_quantity": "1", "confirm_loss": True, "loss_reason": "Secret mishap"}
    assert _receive(admin, moved, "2", **lost).status_code == 201
    sender, _, _ = _staff(flask_app, admin, shed)
    receiver, _, _ = _staff(flask_app, admin, bond)

    def everything(client):
        return (
            client.get(f"{API}/{moved}").get_json(),
            client.get(API).get_json()["transfers"][0],
            client.get(f"/core/site-transfers/{moved}/docket", headers=PAGE).get_data(as_text=True),
        )

    detail, listed, docket = everything(sender)
    assert detail["transfer"] == listed
    assert (listed["source_site_name"], listed["destination_site_name"]) == (shed.name, bond.name)
    assert (listed["received_quantity"], listed["confirmed_loss_quantity"]) == ("2.0000", "1.0000")
    assert listed["source_item_id"] == str(mine.id) and listed["source_location_id"] == str(mine.location_id)
    assert listed["destination_location_id"] is None
    (receipt,) = detail["receipts"]
    assert receipt["loss_reason"] is None and receipt["stock_item_id"] is None and receipt["short_quantity"] == "1.0000"
    assert "1 Shed Lane" in docket and "Secret" not in docket and "Secret" not in str(detail)

    detail, listed, docket = everything(receiver)
    assert listed["source_item_id"] is None and listed["source_location_id"] is None
    assert listed["destination_location_id"] == str(vault.id)
    (receipt,) = detail["receipts"]
    assert receipt["loss_reason"] == "Secret mishap" and receipt["stock_item_id"]
    assert "2 Secret Road" in docket and "1 Shed Lane" not in docket
    # A lot's label carries how much was on the sender's shelf, and stands in for a missing batch number.
    assert mine.display_label not in docket
    # Someone at every site sees both ends, as before, without the added answers.
    detail, listed, docket = everything(admin)
    assert listed["source_item_id"] and listed["destination_location_id"] and "can_receive" not in listed
    assert "1 Shed Lane" in docket and "2 Secret Road" in docket
    assert mine.display_label and mine.display_label in docket


def test_a_docket_leaves_out_licences_and_approvals(three_sites, db, flask_app, switched_on):
    _o, admin, shed, bond, _cellar, mine, _theirs, _vault = three_sites
    moved = UUID(_sent(admin, mine, bond)["id"])
    db.execute(text("SELECT set_config('app.migration_mode','1',true)"))
    db.execute(
        text(
            """UPDATE site_stock_transfers SET decision_snapshot='{"authority": {"reference": "CUS-77"}}' WHERE id=:i"""
        ),
        {"i": moved},
    )
    db.commit()
    page = f"/core/site-transfers/{moved}/docket"
    assert "CUS-77" in admin.get(page).get_data(as_text=True)
    for site in (shed, bond):
        staff, _, _ = _staff(flask_app, admin, site)
        shown = staff.get(page, headers=PAGE).get_data(as_text=True)
        assert "CUS-77" not in shown and "printed by someone who works at every site" in shown


def test_the_sender_does_not_receive(three_sites, db, flask_app, switched_on):
    o, admin, shed, bond, _cellar, mine, _theirs, _vault = three_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    moved = _sent(staff, mine, bond)["id"]
    before = _books(db, o.id)
    for more in ({}, {"confirm_extra": True, "extra_reason": "More"}, {"short_quantity": "1", "confirm_loss": True}):
        assert _receive(staff, moved, "1", **more).status_code == 403
    assert _books(db, o.id) == before


def test_an_extra_needs_both_ends_and_says_nothing_of_the_other_shelf(three_sites, db, flask_app, switched_on):
    """The extra comes off the source site's books, and the usual refusal says how much is left there."""
    o, admin, shed, bond, _cellar, mine, _theirs, _vault = three_sites
    moved = _sent(admin, mine, bond)["id"]
    extra = {"confirm_extra": True, "extra_reason": "Miscounted"}
    receiver, _, _ = _staff(flask_app, admin, bond)
    before = _books(db, o.id)
    answers = _answers(_receive(receiver, moved, quantity, **extra) for quantity in ("4", "7", "9999"))
    assert len(answers) == 1 and next(iter(answers))[0] == 403
    assert _books(db, o.id) == before
    both, _, _ = _staff(flask_app, admin, shed, bond)
    assert both.get(f"{API}/{moved}").get_json()["transfer"]["can_record_extra"] is True
    assert _receive(both, moved, "7", **extra).status_code == 201
    assert (mine.id, shed.id, Decimal(13)) in _books(db, o.id)[0]


def test_the_move_form_offers_their_stock_and_only_names_other_sites(three_sites, db, flask_app, switched_on):
    _o, admin, shed, bond, cellar, mine, theirs, vault = three_sites
    staff, _, _ = _staff(flask_app, admin, shed)
    mine.barcode = "0123456789012"
    theirs.barcode = "123456789012"
    db.commit()
    scanned = staff.get(f"{API}/options?scan=123456789012").get_json()
    assert [lot["id"] for lot in scanned["stock"]] == [str(mine.id)]
    offered = staff.get(f"{API}/options").get_json()
    assert offered["limited_to_sites"] is True
    assert [lot["id"] for lot in offered["stock"]] == [str(mine.id)]
    assert {place["site_id"] for place in offered["locations"]} == {str(shed.id)}
    assert {str(bond.id), str(cellar.id)} <= {site["id"] for site in offered["sites"]}
    assert all(set(site) == {"id", "name"} for site in offered["sites"]) and "Secret" not in str(offered)
    everyone = admin.get(f"{API}/options").get_json()
    assert everyone["limited_to_sites"] is False
    assert str(theirs.id) in str(everyone["stock"]) and str(vault.id) in str(everyone["locations"])


def test_a_role_that_only_looks_moves_nothing(three_sites, db, flask_app, switched_on):
    o, admin, shed, bond, _cellar, mine, theirs, _vault = three_sites
    coming = _sent(admin, theirs, shed)["id"]
    staff, _, _ = _staff(flask_app, admin, shed, permissions=["inventory.view"])
    before = _books(db, o.id)
    mine.barcode = "ONLY-VIEW"
    db.commit()
    assert staff.get(f"{API}/options?scan=ONLY-VIEW").get_json()["stock"] == []
    assert staff.get(API).get_json()["transfers"][0]["id"] == coming
    assert _send(staff, mine, bond).status_code == 403 and _receive(staff, coming).status_code == 403
    assert _books(db, o.id) == before


def test_with_customs_rules_on_they_receive_but_do_not_authorise_a_move(three_sites, db, flask_app, switched_on):
    """Sending dutiable stock is a Customs decision, for someone who manages compliance."""
    o, admin, shed, bond, _cellar, mine, theirs, _vault = three_sites
    coming = _sent(admin, theirs, shed)["id"]
    db.add(ComplianceProfile(org_id=o.id, enabled=True, industry_module="nz_alcohol"))
    db.commit()
    staff, _, _ = _staff(flask_app, admin, shed)
    assert staff.get(f"{API}/options").get_json()["requirements"]["can_authorise"] is False
    before = _books(db, o.id)
    refused = _send(staff, mine, bond)
    assert refused.status_code == 400 and "compliance" in refused.get_json()["error"]
    # Receiving gets as far as the Customs check, which this test's undocumented dispatch can't meet.
    assert (
        "Customs" in _receive(staff, coming).get_json()["error"]
        or "dispatch" in _receive(staff, coming).get_json()["error"]
    )
    assert _books(db, o.id) == before


def test_a_repeated_request_after_losing_the_site_says_nothing(three_sites, db, flask_app, switched_on):
    o, admin, shed, bond, cellar, mine, theirs, _vault = three_sites
    staff, _, role = _staff(flask_app, admin, shed)
    coming = _sent(admin, theirs, shed)["id"]
    sent = _send(staff, mine, bond, key="send-1")
    got = _receive(staff, coming, key="get-1")
    assert (sent.status_code, got.status_code) == (201, 201)
    assert _send(staff, mine, bond, key="send-1").get_json()["idempotent_replay"] is True
    assert _receive(staff, coming, key="get-1").get_json()["idempotent_replay"] is True
    lock_role_administration(db, o.id)
    replace_site_config(db, db.get(OrgRole, UUID(role["id"])), "selected", frozenset([cellar.id]))
    db.commit()
    assert _send(staff, mine, bond, key="send-1").status_code == 404
    assert _receive(staff, coming, key="get-1").status_code == 404


def test_a_repeat_already_past_the_first_check_is_checked_again(three_sites, db, flask_app, switched_on):
    """The role changes after the request read the person's sites, and the first request has already been recorded."""
    o, admin, shed, bond, cellar, mine, theirs, _vault = three_sites
    coming = _sent(admin, theirs, shed)["id"]
    _, person, role = _staff(flask_app, admin, shed, bond)
    who = (db, o.id, UUID(person["id"]))
    stale = load_staff_site_scope(*who)
    body = {"source_item_id": str(mine.id), "destination_site_id": str(bond.id), "quantity": "1"}
    body |= {"carrier": "Van", "consignment_reference": "MV-3"}
    extra = {"quantity": "6", "confirm_extra": True, "extra_reason": "Miscounted"}

    def send():
        return service.dispatch(*who, "send-2", body, permit, scope=stale)

    def receive_more():
        return service.receive_with_extra(*who, coming, "get-2", extra, permit, scope=stale)

    for request in (send, receive_more):
        assert request()[1] is False
        db.commit()
        assert request()[1] is True
        db.commit()
    lock_role_administration(db, o.id)
    replace_site_config(db, db.get(OrgRole, UUID(role["id"])), "selected", frozenset([cellar.id]))
    db.commit()
    for request in (send, receive_more):
        with pytest.raises(service.NotFoundError):
            request()
        db.rollback()


def test_the_module_never_looks_at_another_sites_lot(three_sites, db, flask_app, switched_on):
    """Its answer could say something about the lot."""
    o, admin, shed, bond, _cellar, _mine, theirs, _vault = three_sites
    _, person, _ = _staff(flask_app, admin, shed)
    who = (db, o.id, UUID(person["id"]))
    looked = []
    body = {"source_item_id": str(theirs.id), "destination_site_id": str(shed.id), "quantity": "1"}
    with pytest.raises(service.NotFoundError):
        service.dispatch(
            *who, "k", body, permit, lambda *lot: looked.append(lot) or {}, scope=load_staff_site_scope(*who)
        )
    assert looked == []


def test_everyone_else_moves_stock_as_before(three_sites, db, flask_app, switched_on):
    o, admin, shed, bond, _cellar, mine, _theirs, _vault = three_sites
    staff = _login(flask_app, _person(admin, "member")[1])
    unknown = _send(staff, uuid4(), bond)
    assert (unknown.status_code, unknown.get_json()["error"]) == (400, "Source stock not found")
    moved = _sent(staff, mine, bond)["id"]
    assert _receive(staff, moved, "7", confirm_extra=True, extra_reason="Miscounted").status_code == 201


@pytest.mark.parametrize("action", ["send", "receive", "extra"])
@pytest.mark.parametrize("change_first", [True, False])
def test_losing_a_site_and_moving_stock_there_take_turns(three_sites, db, flask_app, switched_on, action, change_first):
    """The request read the person's sites before the change. Whichever takes the lock first finishes first."""
    o, admin, shed, bond, cellar, mine, theirs, _vault = three_sites
    coming = _sent(admin, theirs, shed)["id"]
    _, person, role = _staff(flask_app, admin, shed, bond)
    org_id, person_id, role_id = o.id, UUID(person["id"]), UUID(role["id"])
    cellar_id, bond_id, mine_id = cellar.id, bond.id, mine.id
    stale = load_staff_site_scope(db, org_id, person_id)
    db.rollback()

    def change(session):
        lock_role_administration(session, org_id)
        replace_site_config(session, session.get(OrgRole, role_id), "selected", frozenset([cellar_id]))
        session.flush()

    def record(session):
        who = (session, org_id, person_id)
        try:
            if action == "send":
                body = {"source_item_id": str(mine_id), "destination_site_id": str(bond_id), "quantity": "1"}
                body |= {"carrier": "Van", "consignment_reference": "MV-2"}
                service.dispatch(*who, str(uuid4()), body, permit, scope=stale)
            elif action == "receive":
                service.receive(*who, coming, str(uuid4()), {"quantity": "5"}, permit, scope=stale)
            else:
                body = {"quantity": "6", "confirm_extra": True, "extra_reason": "Miscounted"}
                service.receive_with_extra(*who, coming, str(uuid4()), body, permit, scope=stale)
        except service.NotFoundError:
            session.rollback()
            return False
        return True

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
