"""Connect, disconnect, reconnect and change Xero organisation safely (SALES-NX-CONNECT, spec R7)."""

from __future__ import annotations

import importlib
from datetime import timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
import requests
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.db import engine
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.organisation import Organisation
from app.core.db.models.user import UserRole
from app.features.costing.models import CostingSettings
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_pending_connection import XeroPendingConnection
from app.features.crm.models.xero_tenant import XeroTenant
from app.features.crm.repositories.xero_token_repo import XeroTokenRepository
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services import sales_returns, xero_api_client, xero_switch
from app.features.crm.services.sale_overlaps import SaleOverlapService
from app.features.crm.services.xero_oauth_service import XeroOAuthService
from app.features.crm.services.xero_sync_service import XeroSyncService
from app.features.xero_sync.models.sync_request import XeroSyncRequest
from app.features.xero_sync.services.runner import org_lock
from tests import test_sales_overlaps as overlaps
from tests import test_xero_webhook as webhooks
from tests.costing_helpers import user_client
from tests.sale_alerts import sale_alerts
from tests.sales_xero_helpers import FULL_SCOPES, ScriptedXero, remote_contact, remote_invoice, remote_line, sync
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_invoices import _draft, _line
from tests.test_sales_overlaps import CODE, _approve, _figures, _pairs, _remote_credit, _stock
from tests.test_xero_sync_worker import drain

db = overlaps.db
shop = overlaps.shop
xero_calls = overlaps.xero_calls
xero = overlaps.xero
sold = overlaps.sold
imported = overlaps.imported
receiver = webhooks.receiver

PICKER = "/crm/xero/select-tenant"
DATE = "/api/crm/xero/counts-from"
SALE = 34.5


@pytest.fixture(autouse=True)
def _leave_nothing(db, shop):
    yield
    db.rollback()
    for model in (XeroPendingConnection, CostingSettings):
        db.query(model).filter(model.org_id == shop.org_id).delete(synchronize_session=False)
    db.commit()


def _sale(org, quantity=3, days_ago=0, number="INV-1", **fields):
    contact = org.contacts[0]
    day = sales_today() - timedelta(days=days_ago)
    invoice = remote_invoice(contact, [remote_line(CODE, quantity)], invoice_number=number, date=day, **fields)
    org.invoices.append(invoice)
    return invoice


@pytest.fixture
def first(db, shop, xero):
    """Connected to a first Xero organisation, with one sale of 3 for $34.50 from ten days ago."""
    xero.name = "First Books"
    xero.contacts.append(remote_contact("Harbour Bar"))
    _sale(xero, days_ago=10)
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (SALE, 22)
    return xero


@pytest.fixture
def second(first, monkeypatch):
    """Another Xero organisation: the same sale copied across, and a new one since."""
    other = ScriptedXero(name="Second Books")
    other.contacts.append(remote_contact("Harbour Bar"))
    _sale(other, days_ago=10, number="INV-1")
    _sale(other, days_ago=2, quantity=1, number="INV-2")
    return other


def _sign_in(shop, org, monkeypatch, client=None):
    """Come back from Xero's sign-in, having chosen ``org`` there."""
    client = client or shop.client
    tokens = {"access_token": "new", "refresh_token": "new", "expires_in": 3600, "scope": FULL_SCOPES}
    monkeypatch.setattr(XeroOAuthService, "exchange_code", Mock(return_value=tokens))
    connection = {"id": "", "tenantId": org.tenant_id, "tenantName": org.name, "tenantType": "ORGANISATION"}
    monkeypatch.setattr(XeroOAuthService, "get_connections", Mock(return_value=[connection]))
    with client.session_transaction() as session:
        session["_xero_oauth_state"] = "state"
    return client.get("/crm/xero/callback?state=state&code=code")


def _form(shop, db, org, **fields):
    with shop.client.session_transaction() as session:
        selection = session["_xero_pending_selection"]
    review = xero_switch.review(db, shop.org_id, org.tenant_id)
    db.rollback()
    form = {"selection_id": selection, "tenant_id": org.tenant_id, "switch_from": review and review["from_id"]}
    return {k: v for k, v in {**form, **fields}.items() if v is not None}


def _status(shop):
    resp = shop.client.get("/api/crm/xero/status")
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def _move(shop, db, org, monkeypatch, back_to="/crm/xero/setup", **fields):
    """Sign in, review and confirm, then the first sync."""
    assert _sign_in(shop, org, monkeypatch).location == PICKER
    resp = shop.client.post(PICKER, data=_form(shop, db, org, **fields))
    assert resp.location == back_to, resp.data
    org.install(monkeypatch)
    sync(db, shop.org_id)


def _rows(db, org_id, tenant_id):
    db.expire_all()
    rows = db.query(XeroInvoice).filter_by(org_id=org_id, xero_tenant_id=tenant_id).all()
    return {row.invoice_number: (row.status, row.overlap, float(row.total)) for row in rows}


# --- the same organisation again ----------------------------------------------------------------


def test_disconnecting_keeps_everything_and_the_same_organisation_carries_on(db, shop, first, monkeypatch):
    before = (_figures(db, shop.org_id), _stock(db, shop), _rows(db, shop.org_id, first.tenant_id))
    monkeypatch.setattr("app.features.crm.services.xero_oauth_service.requests.post", Mock())
    assert shop.client.post("/api/crm/xero/disconnect").status_code == 200
    assert _status(shop) == {"connected": False, "is_connected": False, "last_tenant_name": "First Books"}
    assert (_figures(db, shop.org_id), _stock(db, shop), _rows(db, shop.org_id, first.tenant_id)) == before

    _sale(first, quantity=1, number="INV-2")  # sold while disconnected
    # No review: it is the same Xero organisation.
    assert _sign_in(shop, first, monkeypatch).location == "/crm/xero/setup"
    for _ in range(2):
        sync(db, shop.org_id)
        assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (SALE + 11.5, 21)
    assert _status(shop)["counts_from"] is None


def test_an_expired_connection_comes_back_without_a_review(db, shop, first, monkeypatch):
    XeroTokenRepository(db).invalidate(shop.org_id)
    db.commit()
    assert _status(shop)["reconnect_required"] is True
    assert _sign_in(shop, first, monkeypatch).location == "/crm/xero/setup"
    assert _status(shop)["connected"] is True


def test_an_earlier_organisation_that_left_nothing_needs_no_review(db, shop, xero, monkeypatch):
    xero.connect(db, shop.org_id)
    other = ScriptedXero(name="Second Books")
    assert _sign_in(shop, other, monkeypatch).location == "/crm/xero/setup"
    assert _status(shop)["counts_from"] is None


# --- a different organisation ---------------------------------------------------------------------


def test_a_different_organisation_waits_for_a_review(db, shop, first, second, monkeypatch):
    before = (_figures(db, shop.org_id), _stock(db, shop))
    since = db.query(XeroSyncRequest).filter_by(org_id=shop.org_id).count()
    assert _sign_in(shop, second, monkeypatch).location == PICKER
    page = shop.client.get(PICKER).get_data(as_text=True)
    suggested = (sales_today() - timedelta(days=9)).isoformat()  # the day after the last sale
    assert "First Books" in page and "Second Books" in page and f'value="{suggested}"' in page
    # Choosing it without the review connects nothing, and shows the review.
    form = _form(shop, db, second)
    del form["switch_from"]
    assert "What you have now stays" in shop.client.post(PICKER, data=form).get_data(as_text=True)
    assert _status(shop)["tenant_name"] == "First Books"
    assert db.query(XeroSyncRequest).filter_by(org_id=shop.org_id).count() == since
    assert (_figures(db, shop.org_id), _stock(db, shop)) == before


def test_no_code_path_connects_a_different_organisation_unreviewed(db, shop, first):
    tokens = {"access_token": "x", "refresh_token": "x"}
    with pytest.raises(xero_switch.XeroSwitchNeedsReviewError):
        XeroOAuthService(db).store_tokens(shop.org_id, tokens, {"tenantId": "another", "tenantName": "Another"})
    assert XeroTokenRepository(db).get(shop.org_id).xero_tenant_id == first.tenant_id


def test_a_copied_sale_counts_once_after_the_move(db, shop, first, second, monkeypatch):
    old = _rows(db, shop.org_id, first.tenant_id)
    _move(shop, db, second, monkeypatch)
    for full in (True, False, True):
        sync(db, shop.org_id, full=full)
        # $34.50 once and the new $11.50; 25 - 3 - 1.
        assert (_figures(db, shop.org_id), _stock(db, shop)) == ((SALE + 11.5, 2, SALE + 11.5), 21)
    assert _rows(db, shop.org_id, first.tenant_id) == old, "the first organisation's records are untouched"
    assert _rows(db, shop.org_id, second.tenant_id) == {
        "INV-1": ("AUTHORISED", "earlier", SALE),
        "INV-2": ("AUTHORISED", None, 11.5),
    }
    start = (sales_today() - timedelta(days=9)).isoformat()
    held = shop.client.get("/api/crm/sale-overlaps/held").get_json()
    assert held["earlier"] == [
        {"organisation": "Second Books", "from": start, "count": 1, "currency": "NZD", "total": SALE}
    ]
    # The two Harbour Bars are not joined by the move.
    names = db.query(XeroContact.name, XeroContact.xero_tenant_id).filter_by(org_id=shop.org_id, name="Harbour Bar")
    assert {tenant for _name, tenant in names} == {first.tenant_id, second.tenant_id}


def test_the_date_can_be_changed_and_changed_back(db, shop, first, second, monkeypatch):
    _move(shop, db, second, monkeypatch)
    start = _status(shop)["counts_from"]
    early = (sales_today() - timedelta(days=30)).isoformat()
    for _ in range(2):  # the same date twice changes nothing more
        resp = shop.client.put(DATE, json={"counts_from": early})
        assert resp.status_code == 200 and resp.get_json()["held"]["earlier"] == []
        assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (2 * SALE + 11.5, 18)
    sync(db, shop.org_id)
    assert _stock(db, shop) == 18
    assert shop.client.put(DATE, json={"counts_from": start}).status_code == 200
    assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (SALE + 11.5, 21)
    events = db.query(EntityEvent).filter_by(org_id=shop.org_id, event_type="crm_xero.counts_from_changed").count()
    assert events == 2


def test_a_sale_whose_date_moves_in_xero_follows_the_date(db, shop, first, second, monkeypatch):
    _move(shop, db, second, monkeypatch)
    second.invoices[0].date = sales_today()
    sync(db, shop.org_id, full=False)
    assert _stock(db, shop) == 18
    second.invoices[0].date = sales_today() - timedelta(days=20)
    sync(db, shop.org_id, full=False)
    assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (SALE + 11.5, 21)


def test_a_sale_with_a_return_is_not_held_by_a_later_date(db, shop, first, second, monkeypatch):
    _move(shop, db, second, monkeypatch, counts_from=(sales_today() - timedelta(days=5)).isoformat())
    invoice = db.query(XeroInvoice).filter_by(org_id=shop.org_id, invoice_number="INV-2").one()
    allocation = (
        db.query(SalesFifoAllocation).filter_by(org_id=shop.org_id, xero_invoice_id=invoice.xero_invoice_id).one()
    )
    sales_returns.record_return(
        db,
        shop.org_id,
        None,
        condition="resaleable",
        quantity="1",
        received_on=sales_today(),
        allocation_id=allocation.id,
    )
    db.commit()
    stock = _stock(db, shop)
    assert shop.client.put(DATE, json={"counts_from": sales_today().isoformat()}).status_code == 200
    db.refresh(invoice)
    assert invoice.overlap is None and _stock(db, shop) == stock
    # Nor when it was suspected to be a biz-e sale and that one is voided.
    shop.client.put("/api/crm/invoice-destination", json={"issue_invoices_in": "bize"})
    draft = _draft(shop, [_line(shop, quantity="1")])
    invoice.reference = _approve(shop, draft["id"])["invoice_number"]
    db.commit()
    SaleOverlapService(db).settle(shop.org_id)
    db.commit()
    assert _pairs(shop)["items"][0]["stock_tied"] is True
    assert shop.client.post(f"/api/crm/invoices/{draft['id']}/void").status_code == 200
    db.refresh(invoice)
    assert _pairs(shop)["items"] == [] and invoice.overlap is None and _stock(db, shop) == stock


def test_credit_notes_follow_the_date_too(db, shop, first, second, monkeypatch):
    note = _remote_credit(second.contacts[0], second.invoices[0])
    note.date = sales_today() - timedelta(days=10)
    second.credit_notes.append(note)
    _move(shop, db, second, monkeypatch)
    row = db.query(XeroCreditNote).filter_by(org_id=shop.org_id, xero_credit_note_id=note.credit_note_id).one()
    assert row.overlap == "earlier"
    shop.client.put(DATE, json={"counts_from": (sales_today() - timedelta(days=30)).isoformat()})
    db.refresh(row)
    assert row.overlap is None


def test_a_biz_e_sale_copied_to_a_second_organisation_counts_once(db, shop, xero, imported, monkeypatch):
    """biz-e, then two Xero organisations, all with the same sale: decided for the first, held for the second."""
    pair = _pairs(shop)["items"][0]["id"]
    assert overlaps._decide(shop, pair, True).status_code == 200
    second = ScriptedXero(name="Second Books")
    second.contacts.append(remote_contact("Corner Store"))
    _sale(second, number="INV-9")
    assert xero_switch.review(db, shop.org_id, second.tenant_id)["counts_from"] == sales_today() + timedelta(days=1)
    _move(shop, db, second, monkeypatch)
    assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (SALE, 22)
    assert _rows(db, shop.org_id, second.tenant_id)["INV-9"][1] == "earlier"


@pytest.mark.parametrize("raw", ["soon", "", "2026-13-01", "9999-01-01"])
def test_a_date_that_makes_no_sense_changes_nothing(db, shop, first, second, monkeypatch, raw):
    _sign_in(shop, second, monkeypatch)
    if raw:
        resp = shop.client.post(PICKER, data=_form(shop, db, second, counts_from=raw))
        assert resp.status_code == 200 and b'role="alert"' in resp.data
        assert _status(shop)["tenant_name"] == "First Books"
    _move(shop, db, second, monkeypatch)
    start = _status(shop)["counts_from"]
    assert shop.client.put(DATE, json={"counts_from": raw}).status_code == 400
    assert _status(shop)["counts_from"] == start


def test_a_review_of_what_is_no_longer_connected_is_shown_again(db, shop, first, second, monkeypatch):
    """Two people: one reviews a move from First to Second; meanwhile the other moves to Third."""
    _sign_in(shop, second, monkeypatch)
    form = _form(shop, db, second)
    third = ScriptedXero(name="Third Books")
    third.contacts.append(remote_contact("Someone"))
    third.install(monkeypatch).connect(db, shop.org_id)
    sync(db, shop.org_id)
    # Connecting cleared the pending selection, so stage it again for the same person.
    _sign_in(shop, second, monkeypatch)
    form["selection_id"] = _form(shop, db, second)["selection_id"]
    page = shop.client.post(PICKER, data=form).get_data(as_text=True)
    assert "has changed since" in page and "Third Books" in page
    assert _status(shop)["tenant_name"] == "Third Books"


def test_going_back_keeps_the_first_organisations_sales(db, shop, first, second, monkeypatch):
    _move(shop, db, second, monkeypatch)
    before = (_figures(db, shop.org_id), _stock(db, shop))
    assert _sign_in(shop, first, monkeypatch).location == PICKER
    assert "You&#39;ve used" in (page := shop.client.get(PICKER).get_data(as_text=True)) or "You've used" in page
    _move(shop, db, first, monkeypatch, counts_from=sales_today().isoformat())  # a date sent anyway is ignored
    assert _status(shop)["counts_from"] is None
    assert (_figures(db, shop.org_id), _stock(db, shop)) == before
    assert shop.client.put(DATE, json={"counts_from": sales_today().isoformat()}).status_code == 409


def test_purchases_from_before_the_date_are_not_brought_in_again(db, shop, first, second, monkeypatch):
    _move(shop, db, second, monkeypatch)
    start = sales_today() - timedelta(days=9)
    monkeypatch.setattr("app.core.security.entitlements.org_has_feature", lambda *_a: True)
    db.query(CostingSettings).filter_by(org_id=shop.org_id).delete()
    db.add(CostingSettings(org_id=shop.org_id, use_last_known_price=True, start_date=start - timedelta(days=60)))
    db.commit()
    asked = Mock(return_value=[])
    client = xero_api_client.XeroAPIClient
    monkeypatch.setattr(XeroSyncService, "PURCHASE_SCOPES", set())
    monkeypatch.setattr(client, "get_base_currency", lambda _c: "NZD")
    for name in ("get_accounts", "get_bills", "get_bill_credit_notes"):
        monkeypatch.setattr(client, name, lambda _c, **_kw: [])
    monkeypatch.setattr(client, "get_bank_transactions", lambda _c, **kw: asked(**kw))
    sync(db, shop.org_id)
    asked.assert_called_once_with(modified_after=None, from_date=start)


# --- an earlier organisation's own records --------------------------------------------------------


@pytest.mark.parametrize("what", ["pdf", "view-url"])
def test_an_earlier_organisations_invoice_is_never_asked_of_the_new_one(db, shop, first, second, monkeypatch, what):
    _move(shop, db, second, monkeypatch)
    asked = []
    client = xero_api_client.XeroAPIClient
    # Real pinning, no network: the token check runs before the call would.
    monkeypatch.setattr(client, "_get_api_client", _pinned_client(asked))
    row = db.query(XeroInvoice).filter_by(org_id=shop.org_id, xero_tenant_id=first.tenant_id).one()
    resp = shop.client.get(f"/api/crm/invoices/{row.id}/{what}")
    assert (resp.status_code, resp.get_json()["code"]) == (409, "earlier_xero_organisation")
    assert asked == []


def _pinned_client(asked):
    def get(self):
        self._oauth_service.get_valid_token(self.org_id, expected_tenant_id=self._expected_tenant_id)
        asked.append(self.org_id)
        raise AssertionError("asked the connected Xero organisation for another one's invoice")

    return get


# --- trouble on the way ---------------------------------------------------------------------------


def test_notifications_follow_a_sync_that_is_stopped_part_way(db, shop, xero, monkeypatch):
    """The invoices are committed before Xero says wait, and a stopped sync writes no event."""
    db.get(Organisation, shop.org_id).go_live_date = sales_today()
    db.commit()
    xero.connect(db, shop.org_id)
    assert sale_alerts(shop.client) == []  # read, so the findings are now cached
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    xero.invoices.append(remote_invoice(remote, [remote_line("NOT-MAPPED", 3)], invoice_number="INV-7"))
    limited = Mock(side_effect=xero_api_client.XeroRateLimitedError(60))
    monkeypatch.setattr(xero_api_client.XeroAPIClient, "fetch_all_credit_notes", limited)
    with pytest.raises(xero_api_client.XeroRateLimitedError):
        XeroSyncService(db).full_sync(shop.org_id)
    assert len(sale_alerts(shop.client)) == 1


def test_a_first_sync_that_fails_part_way_counts_nothing_until_it_works(db, shop, xero, sold, monkeypatch):
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    xero.invoices.append(remote_invoice(remote, [remote_line(CODE, 3)], invoice_number="INV-7"))
    xero.connect(db, shop.org_id)
    working = xero_api_client.XeroAPIClient.get_all_invoices
    monkeypatch.setattr(
        xero_api_client.XeroAPIClient, "get_all_invoices", Mock(side_effect=ConnectionError("Xero is down"))
    )
    assert XeroSyncService(db).full_sync(shop.org_id).errors
    assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (SALE, 22)
    monkeypatch.setattr(xero_api_client.XeroAPIClient, "get_all_invoices", working)
    sync(db, shop.org_id, full=False)
    assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (SALE, 22)
    assert _pairs(shop)["total"] == 1


def test_an_outage_is_not_a_disconnection(db, shop, first, monkeypatch):
    """With the sync worker off, the status read renews the token itself."""
    token = XeroTokenRepository(db).get(shop.org_id)
    token.expires_at = token.expires_at - timedelta(hours=2)
    db.commit()
    monkeypatch.setattr("app.features.xero_sync.services.queue.sync_enabled", lambda: False)
    down = Mock(side_effect=requests.ConnectionError("no route"))
    monkeypatch.setattr("app.features.crm.services.xero_oauth_service.requests.post", down)
    assert _status(shop)["connected"] is True
    assert down.called
    destination = shop.client.get("/api/crm/invoice-destination").get_json()["destination"]
    assert destination["xero_connected"] is True


def test_a_move_while_a_sync_runs_keeps_the_two_apart(db, shop, first, second, monkeypatch):
    """The first organisation's invoices arrive just as somebody moves to the second."""
    first.install(monkeypatch)
    fetch = xero_api_client.XeroAPIClient.get_all_invoices

    def fetch_then_move(client, **kwargs):
        rows = fetch(client, **kwargs)
        with Session(engine) as other:
            second.connect(other, shop.org_id, counts_from=sales_today() - timedelta(days=9))
        return rows

    monkeypatch.setattr(xero_api_client.XeroAPIClient, "get_all_invoices", fetch_then_move)
    XeroSyncService(db).full_sync(shop.org_id)
    assert set(_rows(db, shop.org_id, first.tenant_id)) == {"INV-1"}
    assert _rows(db, shop.org_id, second.tenant_id) == {}
    tenant = db.query(XeroTenant).filter_by(org_id=shop.org_id, xero_tenant_id=second.tenant_id).one()
    assert tenant.last_successful_sync_at is None, "the second organisation still needs its first sync"
    second.install(monkeypatch)
    sync(db, shop.org_id)
    assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (SALE + 11.5, 21)


def test_the_date_waits_for_a_running_sync(db, shop, first, second, monkeypatch):
    _move(shop, db, second, monkeypatch)
    monkeypatch.setattr("app.features.crm.services.sale_overlaps.LOCK_WAIT_MS", 100)
    with org_lock(engine, shop.org_id) as held:
        assert held
        resp = shop.client.put(DATE, json={"counts_from": sales_today().isoformat()})
    assert (resp.status_code, resp.get_json()["code"]) == (409, "sync_running")
    assert _stock(db, shop) == 21


def test_a_signed_webhook_goes_through_the_same_checks(db, shop, xero, imported, receiver):
    """End to end: Xero's message, the queue, the worker."""
    assert (_figures(db, shop.org_id)[0], _stock(db, shop)) == (SALE, 22)
    xero.invoices.append(
        remote_invoice(imported.contact, [remote_line(CODE, 2)], invoice_number="INV-8")  # a different sale
    )
    db.query(XeroSyncRequest).filter_by(org_id=shop.org_id).delete()
    db.commit()
    _client, deliver = receiver
    org_id, lots = shop.org_id, [lot.id for lot in shop.lots]
    for ran in (1, 0):  # Xero repeating the same message queues nothing more
        assert deliver([webhooks._event(xero.tenant_id)]).status_code == 200
        assert len(drain(org_id)) == ran
        with Session(engine) as fresh:  # the worker closed the request's session
            stock = sum(float(q) for (q,) in fresh.query(InventoryItem.quantity).filter(InventoryItem.id.in_(lots)))
            assert (_figures(fresh, org_id)[0], stock) == (SALE + 23, 20)
    assert _pairs(shop)["total"] == 1


# --- whose, and who may ---------------------------------------------------------------------------


def test_another_business_on_the_same_two_xero_organisations_is_unaffected(
    db,
    shop,
    first,
    second,
    monkeypatch,
    flask_app,  # noqa: F811
):
    from tests.factories import OrganisationFactory
    from tests.org_purge import purge_orgs

    other = OrganisationFactory()
    db.commit()
    other_id = other.id
    client = user_client(db, flask_app, other)
    try:
        first.connect(db, other_id)
        _move(shop, db, second, monkeypatch)
        assert xero_switch.review(db, other_id, second.tenant_id) is None  # it has no records from the first
        assert client.put(DATE, json={"counts_from": sales_today().isoformat()}).status_code == 409
        assert client.get("/api/crm/sale-overlaps/held").get_json()["earlier"] == []
        tenant = db.query(XeroTenant).filter_by(org_id=other_id).one()
        assert (tenant.xero_tenant_id, tenant.is_connected, tenant.counts_from) == (first.tenant_id, True, None)
    finally:
        db.rollback()
        purge_orgs(db, [other_id])
        db.commit()


@pytest.mark.parametrize("role", [UserRole.SALES, UserRole.AUDITOR, UserRole.PRODUCTION])
def test_changing_the_date_needs_the_right_to_manage_sales(db, shop, first, second, monkeypatch, role):
    _move(shop, db, second, monkeypatch)
    client = user_client(db, shop.app, shop.org, role)
    assert client.put(DATE, json={"counts_from": sales_today().isoformat()}).status_code == 403
    assert client.get(PICKER).status_code in (302, 403)
    assert _stock(db, shop) == 21


def test_a_business_on_one_xero_organisation_works_as_it_did(db, shop, first, monkeypatch):
    """Whistlebird: connected once, never moved. No date, nothing held, no extra stock work."""
    spy = Mock(wraps=SaleOverlapService._before)
    monkeypatch.setattr(SaleOverlapService, "_before", spy)
    _sale(first, days_ago=400, number="OLD-1", quantity=1)
    for full in (True, False):
        sync(db, shop.org_id, full=full)
        assert {overlap for _s, overlap, _t in _rows(db, shop.org_id, first.tenant_id).values()} == {None}
        assert _stock(db, shop) == 21
    spy.assert_not_called()
    assert _status(shop)["counts_from"] is None


def test_the_migration_wont_go_back_while_sales_are_held_by_date(monkeypatch):
    """Without the date they would count again, so the downgrade refuses until none are left."""
    migration = importlib.import_module("app.core.db.migrations.versions.sales_nx_connect_001")
    schema = "connect_" + uuid4().hex
    with engine.connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            connection.execute(text("CREATE TABLE xero_tenants(id int)"))
            for table in migration.DOCUMENTS:
                rule = f"CONSTRAINT ck_{table}_overlap CHECK (overlap IN ('pending', 'duplicate'))"
                connection.execute(text(f"CREATE TABLE {table}(source text, overlap text, {rule})"))
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
            migration.upgrade()
            for table in migration.DOCUMENTS:
                connection.execute(text(f"INSERT INTO {table} VALUES ('xero', 'earlier')"))
                with pytest.raises(RuntimeError, match="1 Xero document"):
                    migration.downgrade()
                connection.execute(text(f"DELETE FROM {table}"))
            migration.downgrade()
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(text("INSERT INTO xero_invoices VALUES ('xero', 'earlier')"))
        finally:
            transaction.rollback()
