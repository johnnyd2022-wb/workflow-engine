"""The steps after connecting Xero (SALES-NX-ONBOARD, spec sales_without_xero R8)."""

from __future__ import annotations

import importlib
import threading
from unittest.mock import Mock
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db import engine
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.user import UserRole
from app.features.crm.models.xero_tenant import XeroTenant
from app.features.crm.repositories.xero_token_repo import XeroTokenRepository
from app.features.crm.services import xero_api_client, xero_setup
from tests import test_sales_xero_connect as connect
from tests.costing_helpers import user_client
from tests.factories import OrganisationFactory
from tests.sales_xero_helpers import ScriptedXero, remote_contact, remote_invoice, remote_line, sync
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_overlaps import CODE, _figures, _stock
from tests.test_sales_xero_connect import SALE, _move, _sign_in, _status
from tests.test_xero_sync_worker import drain

db = connect.db
shop = connect.shop
xero_calls = connect.xero_calls
xero = connect.xero
sold = connect.sold
imported = connect.imported
first = connect.first
second = connect.second
_leave_nothing = connect._leave_nothing

SETUP = "/api/crm/xero/setup"
PAGE = "/crm/xero/setup"
SALES = "/crm/customers?xero_connected=1"


def _setup(shop, client=None):
    resp = (client or shop.client).get(SETUP)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _finish(shop, client=None):
    resp = (client or shop.client).post(f"{SETUP}/finish")
    return resp.status_code, resp.get_json()


def _answer(shop, where="bize"):
    resp = shop.client.put("/api/crm/invoice-destination", json={"issue_invoices_in": where})
    assert resp.status_code == 200, resp.get_json()


def _events(db, org_id):
    db.expire_all()
    return db.query(EntityEvent).filter_by(org_id=org_id, event_type="crm_xero.setup_finished").all()


# --- from connecting to finished ------------------------------------------------------------------


def test_connecting_leads_through_setup_and_back_to_sales(db, shop, xero, sold, monkeypatch):
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    xero.invoices.append(remote_invoice(remote, [remote_line(CODE, 3)], invoice_number="INV-7"))
    assert _setup(shop) == {"connected": False}
    assert _finish(shop)[1]["code"] == "xero_not_connected"

    assert _sign_in(shop, xero, monkeypatch).location == PAGE
    state = _setup(shop)
    assert (state["import"]["state"], state["review"], state["can_finish"]) == ("running", None, False)
    assert state["organisation"] == xero.name and state["finished"] is False
    assert (_finish(shop)[0], _finish(shop)[1]["code"]) == (409, "import_not_done")

    drain(shop.org_id)
    state = _setup(shop)
    assert {k: state["import"][k] for k in ("state", "customers", "sales")} == {
        "state": "done",
        "customers": 1,
        "sales": 1,
    }
    assert [c["name"] for c in state["review"]["customers"]["items"]] == ["Corner Store"]
    assert state["review"]["sales"]["count"] == 1
    # Nothing has been decided, so the copy counts nowhere and took no stock.
    assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (SALE, 22)
    assert state["destination"]["answered"] is False and state["can_finish"] is False
    assert (_finish(shop)[0], _finish(shop)[1]["code"]) == (409, "destination_required")

    _answer(shop)
    assert _setup(shop)["can_finish"] is True
    assert _finish(shop) == (200, {"finished": True})
    # What was left is still held: finishing decides nothing.
    assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (SALE, 22)
    state = _setup(shop)
    assert state["finished"] is True and state["review"]["sales"]["count"] == 1
    assert [e.payload["sales_left"] for e in _events(db, shop.org_id)] == [1]
    # The same organisation signs in again: straight back to Sales.
    assert _sign_in(shop, xero, monkeypatch).location == SALES


def test_nothing_to_sort_out_when_nothing_clashes(db, shop, xero, monkeypatch):
    remote = remote_contact("Somebody New")
    xero.contacts.append(remote)
    xero.invoices.append(remote_invoice(remote, [remote_line(CODE, 1)]))
    _sign_in(shop, xero, monkeypatch)
    drain(shop.org_id)
    review = _setup(shop)["review"]
    assert review["customers"] == {"count": 0, "items": []}
    assert (review["sales"]["count"], review["sales"]["credit_notes"], review["sales"]["counted_twice"]) == (0, 0, 0)
    assert review["products"] == {"suggestions": 0, "sale_lines": 0, "more": False}


def test_a_sale_that_matches_no_product_is_mentioned(db, shop, xero, monkeypatch):
    remote = remote_contact("Somebody New")
    xero.contacts.append(remote)
    xero.invoices.append(remote_invoice(remote, [remote_line("Something else", 1)]))
    _sign_in(shop, xero, monkeypatch)
    drain(shop.org_id)
    assert _setup(shop)["review"]["products"]["sale_lines"] == 1


def test_an_import_that_fails_can_be_started_again(db, shop, xero, monkeypatch):
    xero.contacts.append(remote_contact("Corner Store"))
    _sign_in(shop, xero, monkeypatch)
    _answer(shop)
    client = xero_api_client.XeroAPIClient
    working = client.get_all_invoices
    monkeypatch.setattr(client, "get_all_invoices", Mock(side_effect=ValueError("Xero said no")))
    drain(shop.org_id)
    state = _setup(shop)
    assert state["import"]["state"] == "failed" and state["import"]["message"]
    assert "Xero said no" not in state["import"]["message"]
    assert _finish(shop)[1]["code"] == "import_not_done"

    monkeypatch.setattr(client, "get_all_invoices", working)
    assert shop.client.post("/api/crm/xero/sync").status_code == 202
    assert _setup(shop)["import"]["state"] == "running"
    drain(shop.org_id)
    assert _setup(shop)["import"]["state"] == "done"
    assert _finish(shop)[0] == 200


def test_an_expired_connection_asks_to_connect_again_and_carries_on(db, shop, xero, monkeypatch):
    _sign_in(shop, xero, monkeypatch)
    drain(shop.org_id)
    _answer(shop)
    XeroTokenRepository(db).invalidate(shop.org_id)
    db.commit()
    state = _setup(shop)
    assert (state["reconnect_required"], state["can_finish"]) == (True, False)
    assert _finish(shop)[1]["code"] == "reconnect_required"
    # Setup isn't finished, so signing in again comes back here with everything still done.
    assert _sign_in(shop, xero, monkeypatch).location == PAGE
    state = _setup(shop)
    assert state["import"]["state"] == "done" and state["can_finish"] is True


def test_disconnecting_half_way_and_connecting_again_carries_on(db, shop, xero, monkeypatch):
    _sign_in(shop, xero, monkeypatch)
    monkeypatch.setattr("app.features.crm.services.xero_oauth_service.requests.post", Mock())
    assert shop.client.post("/api/crm/xero/disconnect").status_code == 200
    assert _setup(shop) == {"connected": False}
    assert "data-xero-setup-notice" not in shop.client.get("/crm").get_data(as_text=True)
    assert _sign_in(shop, xero, monkeypatch).location == PAGE


# --- who is asked -----------------------------------------------------------------------------------


def test_a_connection_from_before_is_never_asked(db, shop, first, monkeypatch):
    """Whistlebird: connected already, so the migration marked it finished."""
    tenant = db.query(XeroTenant).filter_by(org_id=shop.org_id).one()
    tenant.setup_finished_at = tenant.connected_at
    db.commit()
    before = (_figures(db, shop.org_id), _stock(db, shop))
    assert _status(shop)["setup_finished"] is True
    assert "data-xero-setup-notice" not in shop.client.get("/crm").get_data(as_text=True)
    assert _sign_in(shop, first, monkeypatch).location == SALES
    sync(db, shop.org_id)
    assert (_figures(db, shop.org_id), _stock(db, shop)) == before
    assert _finish(shop) == (200, {"finished": True}) and _events(db, shop.org_id) == []


def test_moving_to_another_organisation_opens_setup_again(db, shop, first, second, monkeypatch):
    _answer(shop)
    assert _finish(shop)[0] == 200
    _move(shop, db, second, monkeypatch)
    state = _setup(shop)
    assert (state["organisation"], state["finished"]) == ("Second Books", False)
    assert state["import"]["sales"] == 2, "only the new organisation's sales"
    page = shop.client.get("/crm").get_data(as_text=True)
    assert "data-xero-setup-notice" in page
    # Back to the first one, which was finished.
    _move(shop, db, first, monkeypatch, back_to=SALES)
    assert _setup(shop)["finished"] is True


def test_the_connection_changes_while_somebody_finishes(db, shop, first, monkeypatch):
    _answer(shop)
    state = xero_setup.setup_state(db, shop.org_id)
    third = ScriptedXero(name="Third Books")

    def moved_meanwhile(session, org_id):
        third.connect(session, org_id)
        return state

    monkeypatch.setattr(xero_setup, "setup_state", moved_meanwhile)
    status, body = _finish(shop)
    assert (status, body["code"]) == (409, "xero_changed")
    db.expire_all()
    assert {t.setup_finished_at for t in db.query(XeroTenant).filter_by(org_id=shop.org_id)} == {None}


def test_two_people_finishing_at_once_record_it_once(db, shop, first):
    _answer(shop)
    ready = threading.Barrier(2, timeout=20)
    real = xero_setup.setup_state
    problems = []

    def together(session, org_id):
        state = real(session, org_id)
        ready.wait()
        return state

    def one():
        try:
            with Session(engine) as session:
                xero_setup.finish(session, shop.org_id)
        except Exception as exc:  # noqa: BLE001 -- reported by the assert below
            problems.append(exc)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(xero_setup, "setup_state", together)
        people = [threading.Thread(target=one) for _ in range(2)]
        for person in people:
            person.start()
        for person in people:
            person.join(30)
    assert problems == [] and len(_events(db, shop.org_id)) == 1
    assert _finish(shop)[0] == 200 and len(_events(db, shop.org_id)) == 1


# --- permissions and other organisations ------------------------------------------------------------


def test_viewing_is_open_to_sales_and_finishing_is_not(db, shop, first, flask_app):  # noqa: F811
    _answer(shop)
    viewer = user_client(db, flask_app, shop.org, permissions=["sales.view"])
    assert _setup(shop, viewer)["can_finish"] is True
    page = viewer.get(PAGE).get_data(as_text=True)
    assert "Someone who manages Sales needs to finish this" in page and '@click="finish()"' not in page
    assert _finish(shop, viewer)[0] == 403
    outsider = user_client(db, flask_app, shop.org, permissions=["inventory.view"])
    assert outsider.get(SETUP).status_code == 403
    assert outsider.get(PAGE).status_code in (302, 403)
    assert _events(db, shop.org_id) == [] and _setup(shop)["finished"] is False


def test_another_organisation_sees_and_finishes_only_its_own(db, shop, first, flask_app):  # noqa: F811
    _answer(shop)
    other = OrganisationFactory()
    db.commit()
    client = user_client(db, flask_app, other, role=UserRole.ADMIN)
    assert _setup(shop, client) == {"connected": False}
    assert _finish(shop, client)[1]["code"] == "xero_not_connected"
    assert _setup(shop)["finished"] is False
    assert _finish(shop)[0] == 200
    assert _setup(shop, client) == {"connected": False}


# --- the Invoices page says what doesn't count --------------------------------------------------------


def test_the_invoices_list_says_which_sales_are_held(db, shop, imported):
    listed = shop.client.get("/api/crm/invoices").get_json()["invoices"]
    assert {(i["source"], i["overlap"]) for i in listed} == {("bize", None), ("xero", "pending")}
    assert "<crm-held-sales>" in shop.client.get("/crm/invoices").get_data(as_text=True)


# --- the migration ------------------------------------------------------------------------------------


def test_the_migration_counts_existing_connections_as_finished(monkeypatch):
    migration = importlib.import_module("app.core.db.migrations.versions.sales_nx_onboard_001")
    schema = "onboard_" + uuid4().hex
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            connection.execute(text("CREATE TABLE xero_tenants(id int)"))
            connection.execute(text("INSERT INTO xero_tenants VALUES (1)"))
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration.upgrade()
            connection.execute(text("INSERT INTO xero_tenants(id) VALUES (2)"))
            rows = connection.execute(text("SELECT id, setup_finished_at IS NOT NULL FROM xero_tenants ORDER BY id"))
            assert [tuple(row) for row in rows] == [(1, True), (2, False)]
            migration.downgrade()
        finally:
            transaction.rollback()
