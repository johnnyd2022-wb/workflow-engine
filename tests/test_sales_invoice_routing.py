"""Where new invoices are issued: Xero or Biz-E (founder decision 9, SALES-NX-ROUTING).

Every request goes through the real routes and access policy. Xero is never called: building a Xero
API client fails the test (``xero_calls``), and the Xero-draft path is a recording stand-in for
``CRMService.create_customer_invoice`` that answers like Xero would, or fails like an expired
connection or an outage.
"""

from __future__ import annotations

import json
import threading
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import requests
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from xero_python.exceptions import ApiException

from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.user import UserRole
from app.core.utils.time import utc_now
from app.features.crm.models.sales_invoice_routing import SalesInvoiceRouting
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_oauth_token import XeroOAuthToken
from app.features.crm.models.xero_tenant import XeroTenant
from app.features.crm.services import bize_invoices, invoice_routing
from app.features.crm.services.crm_service import CRMService
from app.features.crm.services.xero_api_client import XeroAPIClient
from app.features.crm.services.xero_oauth_service import XeroTokenExpiredError
from tests import test_sales_bize_invoices as invoices
from tests.costing_helpers import user_client
from tests.factories import OrganisationFactory
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_invoices import _drop_org, _line

db = invoices.db
shop = invoices.shop
xero_calls = invoices.xero_calls

SETTING = "/api/crm/invoice-destination"


@pytest.fixture
def xero_drafts(monkeypatch):
    """The Xero-draft path, recorded. ``fail`` makes the next call raise that exception.

    ``tokens`` records each call's ``request_token`` (Xero's idempotency key is built from it)."""
    state = {"calls": [], "fail": None, "tokens": [], "tenants": []}

    def create(self, contact_id, org_id, data, *, request_token=None, expected_tenant_id=None):
        state["calls"].append((contact_id, org_id, dict(data)))
        state["tokens"].append(request_token)
        state["tenants"].append(expected_tenant_id)
        if state["fail"] is not None:
            raise state["fail"]
        return {"id": str(uuid4()), "source": "xero", "status": "DRAFT"}

    monkeypatch.setattr(CRMService, "create_customer_invoice", create)
    return state


def _connect(db, shop, *, token_valid=True):
    tenant_id = str(uuid4())
    tenant = XeroTenant(
        org_id=shop.org_id, xero_tenant_id=tenant_id, xero_tenant_name="Whistle Xero", is_connected=True
    )
    db.add(tenant)
    db.add(
        XeroOAuthToken(
            org_id=shop.org_id,
            xero_tenant_id=tenant_id,
            access_token_encrypted="x",
            refresh_token_encrypted="y",
            expires_at=utc_now() + timedelta(minutes=30),
            is_valid=token_valid,
        )
    )
    db.commit()
    return tenant


def _xero_customer(db, shop, name="Xero Store"):
    contact = XeroContact(org_id=shop.org_id, source="xero", name=name, xero_contact_id=str(uuid4()))
    db.add(contact)
    db.commit()
    return contact


def _create(shop, contact, client=None, headers=None, **fields):
    body = {"invoice_date": utc_now().date().isoformat(), "line_items": [_line(shop, quantity=1)], **fields}
    # A fresh key per call unless the test passes its own (the route requires one).
    headers = {"Idempotency-Key": str(uuid4())} if headers is None else headers
    return (client or shop.client).post(f"/api/crm/customers/{contact.id}/invoices", json=body, headers=headers)


def _state(shop, client=None, **params):
    resp = (client or shop.client).get(SETTING, query_string=params)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["destination"]


def _choose(shop, value, client=None):
    return (client or shop.client).put(SETTING, json={"issue_invoices_in": value})


def _invoice_rows(db, org_id):
    db.expire_all()
    return sorted(
        (str(i.id), i.source, i.status, i.invoice_number, str(i.total), i.updated_at)
        for i in db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id)
    )


def _bize_count(db, org_id):
    db.expire_all()
    return db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id, XeroInvoice.source == "bize").count()


# --- defaults --------------------------------------------------------------------------------------


def test_no_xero_issues_in_biz_e_and_xero_cannot_be_chosen(db, shop, xero_calls, xero_drafts):
    state = _state(shop)
    assert (state["issue_invoices_in"], state["preference"], state["reason"]) == ("bize", None, "xero_not_connected")
    assert state["choices"] == ["bize"]

    resp = _choose(shop, "xero")
    assert resp.status_code == 409, resp.get_json()
    assert resp.get_json()["code"] == "xero_not_connected"
    assert db.query(SalesInvoiceRouting).filter(SalesInvoiceRouting.org_id == shop.org_id).count() == 0

    assert _create(shop, shop.contact).get_json()["invoice"]["source"] == "bize"
    assert xero_drafts["calls"] == [] and xero_calls == []


def test_connected_defaults_to_xero_drafts(db, shop, xero_calls, xero_drafts):
    _connect(db, shop)
    customer = _xero_customer(db, shop)
    state = _state(shop)
    assert (state["issue_invoices_in"], state["preference"], state["reason"]) == ("xero", None, "default_connected")
    assert state["choices"] == ["xero", "bize", "ask"]
    assert not state["xero_reconnect_required"]

    resp = _create(shop, customer, destination="xero")
    assert resp.status_code == 201, resp.get_json()
    assert len(xero_drafts["calls"]) == 1
    assert "destination" not in xero_drafts["calls"][0][2], "the routing field is not passed on to Xero"
    assert _bize_count(db, shop.org_id) == 0


# --- choosing Biz-E with Xero connected -----------------------------------------------------------


def test_choosing_biz_e_with_xero_connected_issues_biz_e_invoices_and_never_calls_xero(
    db, shop, xero_calls, xero_drafts
):
    _connect(db, shop)
    customer = _xero_customer(db, shop)
    resp = _choose(shop, "bize")
    assert resp.status_code == 200, resp.get_json()
    state = resp.get_json()["destination"]
    assert (state["issue_invoices_in"], state["preference"], state["reason"]) == ("bize", "bize", "preference")
    assert bize_invoices.issues_in_bize(db, shop.org_id)

    for contact in (customer, shop.contact):  # a Xero customer and a Biz-E-only one
        resp = _create(shop, contact, destination="bize")
        assert resp.status_code == 201, resp.get_json()
        assert resp.get_json()["invoice"]["source"] == "bize"
    assert xero_drafts["calls"] == [] and xero_calls == []

    # Back to the default: the next one is a Xero draft again.
    assert _choose(shop, None).get_json()["destination"]["issue_invoices_in"] == "xero"
    assert _create(shop, customer).status_code == 201
    assert len(xero_drafts["calls"]) == 1


def test_choosing_is_recorded_once_with_who_and_from_what(db, shop):
    _connect(db, shop)
    assert _choose(shop, "bize").status_code == 200
    assert _choose(shop, "bize").status_code == 200, "choosing the same again is fine"
    db.expire_all()
    row = db.query(SalesInvoiceRouting).filter(SalesInvoiceRouting.org_id == shop.org_id).one()
    assert row.issue_invoices_in == "bize" and row.updated_by is not None
    events = (
        db.query(EntityEvent)
        .filter(EntityEvent.org_id == shop.org_id, EntityEvent.event_type == "crm_invoice_destination.changed")
        .all()
    )
    assert len(events) == 1
    assert events[0].payload == {"issue_invoices_in": "bize", "previous": None}


def test_two_first_time_saves_at_once_both_apply_in_turn(db, shop, monkeypatch):
    """Two saves on two connections, both before the org has a row: neither may fail on the unique
    constraint (it was a 500), and the audit trail chains one change onto the other."""
    _connect(db, shop)
    sessions = sessionmaker(bind=db.get_bind())
    both_looked = threading.Barrier(2, timeout=15)
    real_row = invoice_routing._row
    local = threading.local()

    def row_once_both_have_looked(session, org_id, *, lock=False):
        found = real_row(session, org_id, lock=lock)
        if not getattr(local, "waited", False):
            local.waited = True
            both_looked.wait()  # each save has looked, and found no row, before either writes
        return found

    monkeypatch.setattr(invoice_routing, "_row", row_once_both_have_looked)
    outcomes = {}

    def save(value):
        session = sessions()
        try:
            invoice_routing.set_preference(session, shop.org_id, value, None)
            outcomes[value] = "saved"
        except Exception as exc:  # noqa: BLE001 - recorded for the assertion below
            session.rollback()
            outcomes[value] = repr(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=save, args=(value,)) for value in ("bize", "xero")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert outcomes == {"bize": "saved", "xero": "saved"}

    db.expire_all()
    row = db.query(SalesInvoiceRouting).filter(SalesInvoiceRouting.org_id == shop.org_id).one()
    events = [
        e.payload
        for e in db.query(EntityEvent).filter(
            EntityEvent.org_id == shop.org_id, EntityEvent.event_type == "crm_invoice_destination.changed"
        )
    ]
    assert len(events) == 2, events
    first = next(e for e in events if e["previous"] is None)
    second = next(e for e in events if e is not first)
    assert second["previous"] == first["issue_invoices_in"], "the later save saw the earlier one"
    assert row.issue_invoices_in == second["issue_invoices_in"]


def test_a_bad_choice_is_a_400_and_the_database_refuses_one_too(db, shop):
    _connect(db, shop)
    for bad in ("myob", "Xero", 1, True, ["bize"]):
        assert _choose(shop, bad).status_code == 400, bad
    assert shop.client.put(SETTING, json={}).status_code == 400
    db.add(SalesInvoiceRouting(org_id=shop.org_id, issue_invoices_in="myob"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


# --- asked each time, and the prompt on connecting (founder, 2026-12-22) ---------------------------


def test_asked_each_time_the_invoice_goes_where_it_says_and_never_guesses(db, shop, xero_calls, xero_drafts):
    _connect(db, shop)
    customer = _xero_customer(db, shop)
    state = _choose(shop, "ask").get_json()["destination"]
    assert (state["issue_invoices_in"], state["preference"], state["reason"]) == ("ask", "ask", "preference")

    unsaid = _create(shop, customer)
    assert unsaid.status_code == 400
    assert unsaid.get_json()["code"] == "invoice_destination_required"
    assert unsaid.get_json()["destination"]["choices"] == ["xero", "bize", "ask"]
    assert _create(shop, customer, destination="ask").status_code == 400
    assert xero_drafts["calls"] == [] and _bize_count(db, shop.org_id) == 0

    assert _create(shop, customer, destination="bize").get_json()["invoice"]["source"] == "bize"
    assert xero_drafts["calls"] == []
    assert _create(shop, customer, destination="xero").status_code == 201
    assert len(xero_drafts["calls"]) == 1 and _bize_count(db, shop.org_id) == 1

    # A customer Xero doesn't know can still be invoiced in Biz-E, but not in Xero.
    assert _state(shop, customer_id=str(shop.contact.id))["customer"]["link_required"] is True
    refused = _create(shop, shop.contact, destination="xero")
    assert (refused.status_code, refused.get_json()["code"]) == (409, "customer_link_required")
    assert _create(shop, shop.contact, destination="bize").status_code == 201


def test_being_asked_needs_xero_and_a_disconnect_leaves_nothing_to_ask(db, shop, xero_calls, xero_drafts):
    assert _choose(shop, "ask").get_json()["code"] == "xero_not_connected"
    tenant = _connect(db, shop)
    assert _choose(shop, "ask").status_code == 200
    tenant.is_connected = False
    db.commit()
    state = _state(shop)
    assert (state["issue_invoices_in"], state["preference"]) == ("bize", "ask")
    assert _create(shop, shop.contact).get_json()["invoice"]["source"] == "bize"
    tenant.is_connected = True
    db.commit()
    assert _state(shop)["issue_invoices_in"] == "ask"


@pytest.mark.parametrize("answer", ["xero", "bize", "ask", None])
def test_connecting_xero_asks_once_whether_to_make_it_the_default(db, shop, answer):
    assert _state(shop)["connect_prompt"] is False
    tenant = _connect(db, shop)
    state = _state(shop)
    assert (state["connect_prompt"], state["issue_invoices_in"]) == (True, "xero"), "Xero applies meanwhile"
    seller = user_client(db, shop.app, shop.org, role=UserRole.SALES)
    assert _state(shop, client=seller)["connect_prompt"] is False, "only someone who can answer is asked"

    assert _choose(shop, answer).get_json()["destination"]["connect_prompt"] is False
    tenant.connected_at = utc_now()  # signed in to the same Xero organisation again
    db.commit()
    assert _state(shop)["connect_prompt"] is False


def test_an_org_that_chose_biz_e_before_connecting_is_asked_and_keeps_biz_e_meanwhile(db, shop):
    assert _choose(shop, "bize").status_code == 200
    tenant = _connect(db, shop)
    state = _state(shop)
    assert (state["connect_prompt"], state["issue_invoices_in"]) == (True, "bize")
    assert _choose(shop, "bize").get_json()["destination"]["connect_prompt"] is False, "keeping it is an answer"

    tenant.is_connected = False
    db.add(XeroTenant(org_id=shop.org_id, xero_tenant_id=str(uuid4()), xero_tenant_name="Other", is_connected=True))
    db.commit()  # a different Xero organisation
    assert _state(shop)["connect_prompt"] is True


# --- disconnect, expiry, outage -------------------------------------------------------------------


def test_a_deliberate_disconnect_issues_in_biz_e_and_keeps_a_chosen_xero_for_reconnect(
    db, shop, xero_calls, xero_drafts
):
    tenant = _connect(db, shop)
    customer = _xero_customer(db, shop)
    assert _choose(shop, "xero").status_code == 200

    tenant.is_connected = False
    tenant.disconnected_at = utc_now()
    db.commit()
    state = _state(shop)
    assert (state["issue_invoices_in"], state["preference"], state["reason"]) == ("bize", "xero", "xero_not_connected")
    resp = _create(shop, customer, destination="bize")
    assert resp.status_code == 201 and resp.get_json()["invoice"]["source"] == "bize"
    assert xero_drafts["calls"] == []

    tenant.is_connected = True
    db.commit()
    assert _state(shop)["issue_invoices_in"] == "xero", "the chosen Xero applies again on reconnect"
    assert _create(shop, customer, destination="xero").status_code == 201
    assert len(xero_drafts["calls"]) == 1


@pytest.mark.parametrize(
    "failure, status",
    [
        (XeroTokenExpiredError("Xero refresh token rejected — reconnect required."), 401),
        (requests.ConnectionError("xero is down"), 502),
    ],
    ids=["expired-credentials", "outage"],
)
def test_expired_credentials_or_an_outage_never_quietly_issue_in_biz_e(
    db, shop, xero_calls, xero_drafts, failure, status
):
    _connect(db, shop, token_valid=not isinstance(failure, XeroTokenExpiredError))
    customer = _xero_customer(db, shop)
    state = _state(shop)
    assert state["issue_invoices_in"] == "xero"
    assert state["xero_reconnect_required"] is isinstance(failure, XeroTokenExpiredError)
    assert not bize_invoices.issues_in_bize(db, shop.org_id)

    xero_drafts["fail"] = failure
    resp = _create(shop, customer, destination="xero")
    assert resp.status_code == status, resp.get_json()
    if status == 401:
        assert resp.get_json()["code"] == "reconnect_required"
    assert len(xero_drafts["calls"]) == 1, "the write went to Xero"
    assert _bize_count(db, shop.org_id) == 0, "and was not issued in Biz-E instead"


# --- recheck on submit, retries, drafts already started ------------------------------------------


def test_a_submit_for_a_destination_that_changed_is_refused_and_writes_nothing(db, shop, xero_calls, xero_drafts):
    _connect(db, shop)
    customer = _xero_customer(db, shop)
    key = {"Idempotency-Key": f"create-{uuid4()}"}
    page_showed = _state(shop)["issue_invoices_in"]
    assert page_showed == "xero"

    assert _choose(shop, "bize").status_code == 200  # someone else switches meanwhile
    resp = _create(shop, customer, headers=key, destination=page_showed)
    assert resp.status_code == 409, resp.get_json()
    body = resp.get_json()
    assert body["code"] == "invoice_destination_changed"
    assert body["destination"]["issue_invoices_in"] == "bize"
    assert xero_drafts["calls"] == [] and _bize_count(db, shop.org_id) == 0

    # Rechecked and sent again with the same key: issued where the page now says.
    resp = _create(shop, customer, headers=key, destination="bize")
    assert resp.status_code == 201, resp.get_json()
    assert resp.get_json()["invoice"]["source"] == "bize"

    resp = _create(shop, customer, destination="elsewhere")
    assert resp.status_code == 400


def test_a_retry_replays_its_first_answer_after_a_switch(db, shop, xero_calls, xero_drafts):
    _connect(db, shop)
    customer = _xero_customer(db, shop)
    assert _choose(shop, "bize").status_code == 200
    key = {"Idempotency-Key": f"create-{uuid4()}"}
    first = _create(shop, customer, headers=key)
    assert first.status_code == 201

    assert _choose(shop, "xero").status_code == 200
    again = _create(shop, customer, headers=key)
    assert again.status_code == 201
    assert again.get_json() == first.get_json(), "the receipt replays the Biz-E invoice"
    assert xero_drafts["calls"] == [] and _bize_count(db, shop.org_id) == 1


@pytest.mark.parametrize("sent", [None, "xero"], ids=["page-sends-no-destination", "page-sends-xero"])
def test_a_create_xero_may_have_made_stays_with_xero_after_a_switch(db, shop, xero_calls, xero_drafts, sent):
    """Xero made the draft but the reply was lost (502). After a switch to Biz-E, the same request
    must go back to Xero with the same Xero idempotency key, never become a second draft in Biz-E."""
    _connect(db, shop)
    customer = _xero_customer(db, shop)
    key = {"Idempotency-Key": f"create-{uuid4()}"}
    fields = {} if sent is None else {"destination": sent}
    xero_drafts["fail"] = requests.ConnectionError("read timed out after Xero made the draft")
    first = _create(shop, customer, headers=key, **fields)
    assert first.status_code == 502, first.get_json()

    assert _choose(shop, "bize").status_code == 200  # an admin switches before the retry
    xero_drafts["fail"] = None

    # The key can't be reused to issue the same sale in Biz-E instead.
    corrected = _create(shop, customer, headers=key, destination="bize")
    assert corrected.status_code == 409, corrected.get_json()
    assert _bize_count(db, shop.org_id) == 0

    again = _create(shop, customer, headers=key, **fields)
    assert again.status_code == 201, again.get_json()
    assert again.get_json()["invoice"]["source"] == "xero"
    assert _bize_count(db, shop.org_id) == 0, "nothing was issued in Biz-E"
    assert len(xero_drafts["calls"]) == 2
    first_token, retry_token = xero_drafts["tokens"]
    assert first_token and retry_token == first_token, "Xero sees the same idempotency key, so it can't make two"

    replay = _create(shop, customer, headers=key, **fields)
    assert replay.status_code == 201 and replay.get_json() == again.get_json()
    assert replay.headers.get("Idempotent-Replay") == "true"
    assert len(xero_drafts["calls"]) == 2 and _bize_count(db, shop.org_id) == 0


def test_an_unknown_xero_outcome_is_not_reissued_in_biz_e_after_a_disconnect(db, shop, xero_calls, xero_drafts):
    tenant = _connect(db, shop)
    customer = _xero_customer(db, shop)
    key = {"Idempotency-Key": f"create-{uuid4()}"}
    xero_drafts["fail"] = requests.ConnectionError("connection reset")
    assert _create(shop, customer, headers=key).status_code == 502

    tenant.is_connected = False
    tenant.disconnected_at = utc_now()
    db.commit()
    assert _state(shop)["issue_invoices_in"] == "bize"
    for _ in range(2):  # retryable, and still held: the second try gets the same answer
        resp = _create(shop, customer, headers=key)
        assert resp.status_code == 409, resp.get_json()
        assert resp.get_json().get("code") == "xero_outcome_unknown", resp.get_json()
    assert len(xero_drafts["calls"]) == 1 and _bize_count(db, shop.org_id) == 0

    tenant.is_connected = True
    db.commit()
    xero_drafts["fail"] = None
    resp = _create(shop, customer, headers=key)
    assert resp.status_code == 201 and resp.get_json()["invoice"]["source"] == "xero"
    assert _bize_count(db, shop.org_id) == 0


# The real constructor, taken before the ``xero_calls`` fixture refuses it.
_REAL_CLIENT_INIT = XeroAPIClient.__init__


def _swap_xero(db, shop, old):
    """Disconnect ``old`` and connect a different Xero organisation, as the OAuth callback does."""
    new = XeroTenant(org_id=shop.org_id, xero_tenant_id=str(uuid4()), xero_tenant_name="Other", is_connected=True)
    old.is_connected = False
    db.add(new)
    token = db.query(XeroOAuthToken).filter(XeroOAuthToken.org_id == shop.org_id).one()
    token.xero_tenant_id = new.xero_tenant_id
    db.commit()
    return new


def test_an_unknown_xero_outcome_is_never_retried_in_another_xero_organisation(db, shop, xero_calls, xero_drafts):
    """Codex on !848: a lost reply from A, then B connected, and the retry made the invoice in B."""
    first = _connect(db, shop)
    customer = _xero_customer(db, shop)
    key = {"Idempotency-Key": f"create-{uuid4()}"}
    xero_drafts["fail"] = requests.ConnectionError("reply lost")
    assert _create(shop, customer, headers=key).status_code == 502
    xero_drafts["fail"] = None

    second = _swap_xero(db, shop, first)
    for _ in range(2):  # refused, and still held
        resp = _create(shop, customer, headers=key)
        assert (resp.status_code, resp.get_json().get("code")) == (409, "xero_outcome_unknown"), resp.get_json()
    assert len(xero_drafts["calls"]) == 1 and _bize_count(db, shop.org_id) == 0

    second.is_connected = False
    db.commit()
    first.is_connected = True
    db.commit()
    assert _create(shop, customer, headers=key).status_code == 201
    assert xero_drafts["tenants"] == [first.xero_tenant_id] * 2
    assert xero_drafts["tokens"][0] == xero_drafts["tokens"][1], "Xero returns the draft it already made"


@pytest.mark.parametrize("retry", [False, True], ids=["first-send", "retry"])
def test_the_xero_client_sends_nothing_once_the_signed_in_organisation_differs(db, shop, monkeypatch, retry):
    """The swap lands after the route's check: the client compares the sign-in it is about to use."""
    tenant = _connect(db, shop)
    customer = _xero_customer(db, shop)
    key = {"Idempotency-Key": f"create-{uuid4()}"}
    sent = []
    line = {"line_items": [{"description": "Gin 700ml", "quantity": 1, "unit_amount": 50}]}

    def send(self, **kwargs):
        self._get_api_client()  # the real sign-in check; it makes no network call
        sent.append(self._xero_tenant_id)
        raise requests.ConnectionError("reply lost")

    monkeypatch.setattr(XeroAPIClient, "__init__", _REAL_CLIENT_INIT)
    monkeypatch.setattr(XeroAPIClient, "create_invoice", send)
    monkeypatch.setattr("app.features.crm.services.xero_oauth_service.XeroOAuthService.decrypt", lambda self, v: v)
    if retry:
        assert _create(shop, customer, headers=key, **line).status_code == 502
        assert sent == [tenant.xero_tenant_id]
    token = db.query(XeroOAuthToken).filter(XeroOAuthToken.org_id == shop.org_id).one()
    token.xero_tenant_id = str(uuid4())
    db.commit()

    resp = _create(shop, customer, headers=key, **line)
    expected = "xero_outcome_unknown" if retry else "xero_connection_changed"
    assert (resp.status_code, resp.get_json().get("code")) == (409, expected), resp.get_json()
    assert len(sent) == int(retry), "nothing went to the other organisation"

    token.xero_tenant_id = tenant.xero_tenant_id
    db.commit()
    assert _create(shop, customer, headers=key, **line).status_code == 502, "the same key can still go to the first one"
    assert sent == [tenant.xero_tenant_id] * (1 + int(retry))


# --- the Idempotency-Key is required on create (!848 review, note 4504113618) -------------------


@pytest.mark.parametrize("connected", [False, True], ids=["issues-in-biz-e", "issues-in-xero"])
def test_a_create_without_an_idempotency_key_is_refused_before_any_routing(
    db, shop, xero_calls, xero_drafts, connected
):
    if connected:
        _connect(db, shop)
    customer = _xero_customer(db, shop) if connected else shop.contact
    before = _invoice_rows(db, shop.org_id)
    routing_rows = db.query(SalesInvoiceRouting).filter(SalesInvoiceRouting.org_id == shop.org_id).count()
    for headers in ({}, {"Idempotency-Key": ""}):
        resp = _create(shop, customer, headers=headers)
        assert resp.status_code == 400, resp.get_json()
        assert resp.get_json()["code"] == "idempotency_key_required"
        assert "Idempotency-Key" in resp.get_json()["error"]
    assert xero_drafts["calls"] == [], "nothing was sent to Xero"
    assert _invoice_rows(db, shop.org_id) == before, "and nothing was issued in Biz-E"
    db.expire_all()
    assert db.query(SalesInvoiceRouting).filter(SalesInvoiceRouting.org_id == shop.org_id).count() == routing_rows


def test_a_keyless_retry_after_xero_made_the_invoice_cannot_make_a_biz_e_draft(db, shop, xero_calls, xero_drafts):
    """Codex's case: Xero recorded the invoice and answered 502, the org switched to Biz-E, and a
    retry came without a key. That retry used to be issued in Biz-E as a second invoice; now it is
    refused, and the keyed retry goes back to Xero with the same Xero idempotency key."""
    _connect(db, shop)
    customer = _xero_customer(db, shop)
    key = {"Idempotency-Key": f"create-{uuid4()}"}
    xero_drafts["fail"] = _xero_http_error(502, _XERO_JSON_ERROR)
    assert _create(shop, customer, headers=key).status_code == 502
    assert _choose(shop, "bize").status_code == 200
    xero_drafts["fail"] = None

    keyless = _create(shop, customer, headers={})
    assert keyless.status_code == 400, keyless.get_json()
    assert keyless.get_json()["code"] == "idempotency_key_required"
    assert _bize_count(db, shop.org_id) == 0, "no Biz-E draft beside the one Xero made"
    assert len(xero_drafts["calls"]) == 1

    again = _create(shop, customer, headers=key)
    assert again.status_code == 201, again.get_json()
    assert again.get_json()["invoice"]["source"] == "xero"
    assert _bize_count(db, shop.org_id) == 0
    first_token, retry_token = xero_drafts["tokens"]
    assert first_token and retry_token == first_token


def test_a_create_xero_refused_releases_its_key(db, shop, xero_calls, xero_drafts):
    """A definite refusal made nothing, so a corrected request with the same key can run."""
    _connect(db, shop)
    customer = _xero_customer(db, shop)
    key = {"Idempotency-Key": f"create-{uuid4()}"}
    xero_drafts["fail"] = ValueError("line_items[0].description is required")
    assert _create(shop, customer, headers=key).status_code == 400
    assert _choose(shop, "bize").status_code == 200
    resp = _create(shop, customer, headers=key, destination="bize")
    assert resp.status_code == 201 and resp.get_json()["invoice"]["source"] == "bize"


def _xero_http_error(status: int, body: dict | None = None) -> ApiException:
    """What xero_python raises for a non-2xx reply, with Xero's JSON error body when it sent one."""
    data = json.dumps(body).encode() if body is not None else b""
    return ApiException(http_resp=SimpleNamespace(status=status, reason="", data=data, getheaders=dict))


_XERO_JSON_ERROR = {"Type": "Server", "Message": "An error occurred in Xero. Check the API Status page"}


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_a_xero_5xx_with_a_json_body_stays_held_and_never_becomes_a_biz_e_draft(
    db, shop, xero_calls, xero_drafts, status
):
    """A 5xx is Xero failing, whatever its body says: the draft may exist. It is a retryable error
    (not a 400 to correct), and the key stays held to Xero, so after a switch to Biz-E the identical
    request goes back to Xero with the same Xero idempotency key instead of making a second draft."""
    _connect(db, shop)
    customer = _xero_customer(db, shop)
    key = {"Idempotency-Key": f"create-{uuid4()}"}
    xero_drafts["fail"] = _xero_http_error(status, _XERO_JSON_ERROR)
    first = _create(shop, customer, headers=key)
    assert first.status_code == 502, first.get_json()

    assert _choose(shop, "bize").status_code == 200
    xero_drafts["fail"] = None
    again = _create(shop, customer, headers=key)
    assert again.status_code == 201, again.get_json()
    assert again.get_json()["invoice"]["source"] == "xero"
    assert _bize_count(db, shop.org_id) == 0, "no second draft in Biz-E"
    first_token, retry_token = xero_drafts["tokens"]
    assert first_token and retry_token == first_token


@pytest.mark.parametrize("status", [400, 404, 422])
def test_a_definite_xero_4xx_refusal_releases_its_key(db, shop, xero_calls, xero_drafts, status):
    _connect(db, shop)
    customer = _xero_customer(db, shop)
    key = {"Idempotency-Key": f"create-{uuid4()}"}
    xero_drafts["fail"] = _xero_http_error(status, {"Message": "A validation exception occurred"})
    assert _create(shop, customer, headers=key).status_code == 400
    assert _choose(shop, "bize").status_code == 200
    resp = _create(shop, customer, headers=key, destination="bize")
    assert resp.status_code == 201 and resp.get_json()["invoice"]["source"] == "bize"


@pytest.mark.parametrize(
    "exc",
    [
        _xero_http_error(408),
        _xero_http_error(409, {"Message": "A request with this idempotency key is in progress"}),
        _xero_http_error(429),
        _xero_http_error(502, _XERO_JSON_ERROR),
        _xero_http_error(503),
        requests.Timeout("read timed out"),
        requests.exceptions.JSONDecodeError("Expecting value", "<html>", 0),
        json.JSONDecodeError("Expecting value", "", 0),
        RuntimeError("Xero API call failed after max retries"),
    ],
    ids=["408", "409", "429", "502-json", "503", "timeout", "requests-json", "json", "retries-exhausted"],
)
def test_only_a_definite_refusal_counts_as_nothing_made(exc):
    from app.features.crm.routes.api_routes import _xero_definitely_refused

    assert _xero_definitely_refused(exc) is False
    assert _xero_definitely_refused(ValueError("line_items[0].quantity must be > 0")) is True
    assert _xero_definitely_refused(_xero_http_error(400, {"Message": "A validation exception"})) is True


def test_switching_changes_no_invoice_and_biz_e_drafts_carry_on_in_biz_e(db, shop, xero_calls, xero_drafts):
    started = invoices._draft(shop, lines=[_line(shop, quantity=1)])
    approved = invoices._draft(shop, lines=[_line(shop, quantity=2)])
    assert shop.client.post(f"/api/crm/invoices/{approved['id']}/approve").status_code == 200
    before = _invoice_rows(db, shop.org_id)

    # Connect Xero (the default flips to Xero), then choose both ways.
    _connect(db, shop)
    assert _state(shop)["open_bize_drafts"] == 1
    for value in ("bize", "xero", None):
        assert _choose(shop, value).status_code == 200
        assert _invoice_rows(db, shop.org_id) == before, f"choosing {value!r} changed an invoice"
    assert _state(shop)["issue_invoices_in"] == "xero"

    # The Biz-E draft and the approved Biz-E invoice stay editable in Biz-E (decision 3).
    resp = shop.client.patch(f"/api/crm/invoices/{started['id']}", json={"reference": "after the switch"})
    assert resp.status_code == 200, resp.get_json()
    assert shop.client.post(f"/api/crm/invoices/{started['id']}/approve").status_code == 200
    resp = shop.client.patch(f"/api/crm/invoices/{approved['id']}", json={"reference": "edited"})
    assert resp.status_code == 200, resp.get_json()
    assert xero_drafts["calls"] == [] and xero_calls == []


# --- customers only in Biz-E while invoices go to Xero --------------------------------------------


def test_a_biz_e_only_customer_needs_linking_before_a_xero_invoice(db, shop, xero_calls, xero_drafts):
    _connect(db, shop)
    customer = _xero_customer(db, shop)

    state = _state(shop, customer_id=str(shop.contact.id))
    assert state["customer"]["link_required"] is True
    assert state["customer"]["code"] == "customer_link_required"
    actions = {a["action"]: a for a in state["customer"]["actions"]}
    assert actions["link_xero_contact"]["available"] is False, "linking arrives with SALES-NX-IDENTITY"
    assert actions["issue_in_bize"]["available"] is True, "an admin can switch to Biz-E"
    assert _state(shop, customer_id=str(customer.id))["customer"]["link_required"] is False

    resp = _create(shop, shop.contact, destination="xero")
    assert resp.status_code == 409, resp.get_json()
    assert resp.get_json()["code"] == "customer_link_required"
    assert xero_drafts["calls"] == [] and _bize_count(db, shop.org_id) == 0
    db.expire_all()
    assert db.get(XeroContact, shop.contact.id).xero_contact_id is None, "no Xero contact was made"

    # Someone who can't change the setting is told so.
    recorder = user_client(db, shop.app, shop.org, permissions=["sales.view", "sales.record"])
    state = _state(shop, client=recorder, customer_id=str(shop.contact.id))
    assert {a["action"]: a["available"] for a in state["customer"]["actions"]}["issue_in_bize"] is False
    assert state["can_change"] is False

    # Issuing in Biz-E clears it: the same customer can be invoiced there.
    assert _choose(shop, "bize").status_code == 200
    assert _state(shop, customer_id=str(shop.contact.id))["customer"]["link_required"] is False
    assert _create(shop, shop.contact, destination="bize").status_code == 201


# --- access and tenancy ---------------------------------------------------------------------------


def test_reading_needs_sales_view_and_choosing_needs_sales_manage(db, shop, flask_app):  # noqa: F811
    _connect(db, shop)
    viewer = user_client(db, flask_app, shop.org, permissions=["sales.view"])
    assert viewer.get(SETTING).status_code == 200
    assert _choose(shop, "bize", client=viewer).status_code == 403
    recorder = user_client(db, flask_app, shop.org, permissions=["sales.view", "sales.record"])
    assert _choose(shop, "bize", client=recorder).status_code == 403
    seller = user_client(db, flask_app, shop.org, role=UserRole.SALES)
    assert _choose(shop, "bize", client=seller).status_code == 403
    nobody = user_client(db, flask_app, shop.org, permissions=["production.view"])
    assert nobody.get(SETTING).status_code == 403
    manager = user_client(db, flask_app, shop.org, permissions=["sales.view", "sales.manage"])
    assert _choose(shop, "bize", client=manager).status_code == 200
    assert _state(shop)["issue_invoices_in"] == "bize"


def test_one_orgs_choice_and_customers_stay_its_own(db, shop, flask_app, xero_calls, xero_drafts):  # noqa: F811
    _connect(db, shop)
    assert _choose(shop, "bize").status_code == 200
    other = OrganisationFactory()
    db.commit()
    other_id = other.id
    try:
        db.add(XeroTenant(org_id=other_id, xero_tenant_id=str(uuid4()), is_connected=True))
        foreign = XeroContact(org_id=other_id, source="bize", name="Their Store")
        db.add(foreign)
        db.commit()
        other_client = user_client(db, flask_app, other)
        resp = other_client.get(SETTING)
        assert resp.get_json()["destination"]["issue_invoices_in"] == "xero", "the other org keeps its default"
        assert invoice_routing.effective_destination(db, other_id) == "xero"

        # A customer id from another org is not found, and never invoiced.
        assert shop.client.get(SETTING, query_string={"customer_id": str(foreign.id)}).status_code == 404
        assert shop.client.get(SETTING, query_string={"customer_id": "not-a-uuid"}).status_code == 404
        resp = _create(shop, foreign, destination="bize")
        assert resp.status_code == 404, resp.get_json()
        assert db.query(XeroInvoice).filter(XeroInvoice.contact_id == foreign.id).count() == 0
    finally:
        _drop_org(db, other_id)


# --- migration -----------------------------------------------------------------------------------


def test_the_downgrade_refuses_to_forget_a_choice(db, shop):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = importlib.import_module("app.core.db.migrations.versions.sales_nx_routing_001")
    _connect(db, shop)
    assert _choose(shop, "bize").status_code == 200
    connection = db.connection()
    with Operations.context(MigrationContext.configure(connection)):
        with pytest.raises(RuntimeError, match="chose where their invoices are issued"):
            migration.downgrade()
    db.rollback()
    assert db.execute(text("SELECT to_regclass('sales_invoice_routing')")).scalar() is not None
