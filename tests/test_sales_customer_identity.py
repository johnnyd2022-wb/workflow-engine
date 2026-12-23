"""One customer history when a business that sold through Biz-E connects Xero (SALES-NX-IDENTITY)."""

from __future__ import annotations

import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.db import engine
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.user import UserRole
from app.features.compliant.models.cca_transfers import CcaDestination
from app.features.crm.models.crm_note import CRMNote
from app.features.crm.models.crm_task import CRMTask
from app.features.crm.models.customer_link import CustomerLink
from app.features.crm.models.sales_invoice_routing import SalesInvoiceRouting
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services import customer_identity, xero_api_client
from app.features.crm.services.bize_invoices import BizeInvoiceService
from app.features.crm.services.contact_service import ContactSyncService
from app.features.crm.services.customer_identity import REFERENCES, compare
from app.features.crm.services.sales_returns import _customer_identity
from app.features.xero_sync.services.runner import org_lock
from tests import test_sales_bize_invoices as invoices
from tests.costing_helpers import user_client
from tests.factories import OrganisationFactory
from tests.sales_xero_helpers import ScriptedXero, remote_contact, remote_invoice, remote_line, sync
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_invoices import _draft

db = invoices.db
shop = invoices.shop
xero_calls = invoices.xero_calls


@pytest.fixture
def xero(db, shop, monkeypatch):
    monkeypatch.undo()  # Xero may be built from here; every remote call is scripted
    yield ScriptedXero().install(monkeypatch)
    db.rollback()
    for model in (CcaDestination, XeroCreditNote):  # ``shop`` drops the org and doesn't know these
        db.query(model).filter(model.org_id == shop.org_id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def linked_up(db, shop, xero):
    """Corner Store sold through Biz-E. Xero, now connected, has the same shop with a sale of its own."""
    shop.contact.email_address = "hello@corner.example"
    shop.contact.sync_to_xero = False
    db.add(CRMNote(org_id=shop.org_id, contact_id=shop.contact.id, content="Likes the pink one"))
    db.commit()
    local = _draft(shop)
    assert shop.client.post(f"/api/crm/invoices/{local['id']}/approve").status_code == 200
    remote = remote_contact("Corner Store Ltd", email_address="hello@corner.example", account_number="C-1")
    xero.contacts.append(remote)
    xero.invoices.append(remote_invoice(remote, [remote_line("Tasting fee", 1)], invoice_number="INV-7"))
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    copy = db.query(XeroContact).filter_by(org_id=shop.org_id, xero_contact_id=remote.contact_id).one()
    return SimpleNamespace(remote=remote, copy_id=copy.id, customer_id=shop.contact.id, local=local)


def _link(shop, customer_id, copy_id, client=None, **extra):
    return (client or shop.client).post(
        f"/api/crm/customers/{customer_id}/xero-link", json={"xero_customer_id": str(copy_id), **extra}
    )


def _customers(db, org_id):
    db.expire_all()
    return db.query(XeroContact).filter(XeroContact.org_id == org_id).order_by(XeroContact.name).all()


def _invoice_owners(db, org_id):
    db.expire_all()
    return {i.invoice_number: i.contact_id for i in db.query(XeroInvoice).filter(XeroInvoice.org_id == org_id)}


# --- comparing ----------------------------------------------------------------------------------


def _details(**fields):
    keys = ("account_number", "tax_number", "email_address", "phone_number", "name", "contact_status")
    return SimpleNamespace(**{**dict.fromkeys(keys), **fields})


@pytest.mark.parametrize(
    ("left", "right", "strength"),
    [
        ({"name": "Corner Store"}, {"name": "Corner Store Ltd"}, "possible"),
        ({"email_address": "A@b.nz"}, {"email_address": "a@B.nz"}, "possible"),
        ({"name": "Corner", "email_address": "a@b.nz"}, {"name": "corner", "email_address": "a@b.nz"}, "strong"),
        ({"name": "One", "tax_number": "12-345-678"}, {"name": "Two", "tax_number": "12345678"}, "strong"),
        ({"name": "One", "phone_number": "+64 4 555 0100"}, {"name": "One", "phone_number": "04 555 0100"}, "strong"),
        ({"name": "One", "tax_number": "1"}, {"name": "One", "tax_number": "2"}, "possible"),
        ({"name": "One"}, {"name": "Two"}, None),
    ],
)
def test_a_match_needs_more_than_a_name(left, right, strength):
    verdict = compare(_details(**left), _details(**right))
    assert (verdict and verdict["strength"]) == strength


# --- suggesting, never joining ------------------------------------------------------------------


def test_a_sync_suggests_the_match_and_joins_nothing(db, shop, linked_up):
    assert len(_customers(db, shop.org_id)) == 2
    body = shop.client.get("/api/crm/customer-matches").get_json()
    assert body["unmatched"] == 0
    (row,) = body["customers"]
    assert (row["id"], row["clear"]) == (str(linked_up.customer_id), True)
    assert row["matches"][0]["id"] == str(linked_up.copy_id)
    assert row["matches"][0]["same"] == ["Same email", "Same name"]
    assert len(_customers(db, shop.org_id)) == 2


def test_two_customers_wanting_one_xero_contact_are_never_clear(db, shop, linked_up):
    db.add(XeroContact(org_id=shop.org_id, source="bize", name="Corner store", email_address="hello@corner.example"))
    db.commit()
    rows = shop.client.get("/api/crm/customer-matches").get_json()["customers"]
    assert [row["clear"] for row in rows] == [False, False]


def test_keeping_two_customers_separate_stops_the_suggestion_but_not_a_later_link(db, shop, linked_up):
    url = f"/api/crm/customers/{linked_up.customer_id}"
    for _ in range(2):
        resp = shop.client.post(f"{url}/xero-separate", json={"xero_customer_id": str(linked_up.copy_id)})
        assert resp.status_code == 200, resp.get_json()
    assert db.query(CustomerLink).filter_by(org_id=shop.org_id).count() == 1
    assert shop.client.get(f"{url}/xero-matches").get_json()["matches"] == []
    found = shop.client.get(f"{url}/xero-matches?search=corner").get_json()["matches"]
    assert [m["id"] for m in found] == [str(linked_up.copy_id)]
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200


# --- linking ------------------------------------------------------------------------------------


def test_linking_keeps_the_biz_e_customer_and_gives_it_both_histories(db, shop, xero, linked_up):
    db.add(CRMNote(org_id=shop.org_id, contact_id=linked_up.copy_id, content="Pays late"))
    db.add(CRMTask(org_id=shop.org_id, contact_id=linked_up.copy_id, title="Ring them"))
    db.commit()

    resp = _link(shop, linked_up.customer_id, linked_up.copy_id)
    assert resp.status_code == 200, resp.get_json()
    (customer,) = _customers(db, shop.org_id)
    assert customer.id == linked_up.customer_id
    assert (customer.source, customer.sync_to_xero) == ("bize", False), "its own sync choice is kept"
    assert (customer.xero_contact_id, customer.xero_tenant_id) == (linked_up.remote.contact_id, xero.tenant_id)
    assert (customer.name, customer.account_number) == ("Corner Store Ltd", "C-1")
    assert _invoice_owners(db, shop.org_id) == {"BZ-0001": customer.id, "INV-7": customer.id}
    assert db.query(CRMNote).filter_by(contact_id=customer.id).count() == 2
    assert db.query(CRMTask).filter_by(contact_id=customer.id).count() == 1

    # The next syncs land on the same customer.
    for full in (True, False, True):
        sync(db, shop.org_id, full=full)
    assert [c.id for c in _customers(db, shop.org_id)] == [linked_up.customer_id]


def test_an_address_saved_before_the_link_still_opens_the_customer(shop, linked_up):
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    resp = shop.client.get(f"/crm/customers/{linked_up.copy_id}")
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/crm/customers/{linked_up.customer_id}")
    assert shop.client.get(f"/crm/customers/{linked_up.customer_id}").status_code == 200


def test_a_blank_xero_detail_does_not_erase_the_biz_e_one(db, shop, linked_up):
    shop.contact.phone_number = "04 555 0100"
    db.commit()
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    linked_up.remote.updated_date_utc = datetime.now(UTC)
    sync(db, shop.org_id)
    assert _customers(db, shop.org_id)[0].phone_number == "04 555 0100"


def test_an_unlinked_contact_still_takes_a_blank_from_xero(db, shop, linked_up):
    linked_up.remote.account_number = None
    sync(db, shop.org_id)
    assert db.get(XeroContact, linked_up.copy_id).account_number is None


def test_linking_twice_changes_nothing_and_a_second_customer_is_refused(db, shop, linked_up):
    other = XeroContact(org_id=shop.org_id, source="bize", name="Another Shop")
    db.add(other)
    db.commit()
    other_id = other.id
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    assert db.query(EntityEvent).filter_by(org_id=shop.org_id, event_type="crm_contact.linked_to_xero").count() == 1
    refused = _link(shop, other_id, linked_up.copy_id)
    assert (refused.status_code, refused.get_json()["code"]) == (409, "already_linked")


def test_a_customer_takes_one_contact_per_xero_organisation(db, shop, xero, linked_up):
    second = remote_contact("Corner Store Two")
    xero.contacts.append(second)
    sync(db, shop.org_id)
    second_id = db.query(XeroContact).filter_by(org_id=shop.org_id, xero_contact_id=second.contact_id).one().id
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    refused = _link(shop, linked_up.customer_id, second_id)
    assert (refused.status_code, refused.get_json()["code"]) == (409, "already_linked")


def test_different_gst_numbers_need_a_second_look(db, shop, linked_up):
    shop.contact.tax_number = "111-111-111"
    db.get(XeroContact, linked_up.copy_id).tax_number = "222-222-222"
    db.commit()
    refused = _link(shop, linked_up.customer_id, linked_up.copy_id)
    assert (refused.status_code, refused.get_json()["code"]) == (409, "details_differ")
    assert len(_customers(db, shop.org_id)) == 2
    assert _link(shop, linked_up.customer_id, linked_up.copy_id, confirm_differences=True).status_code == 200


def test_two_controlled_areas_are_not_quietly_merged(db, shop, linked_up):
    for number, owner in enumerate((linked_up.customer_id, linked_up.copy_id)):
        db.add(
            CcaDestination(
                org_id=shop.org_id,
                contact_id=owner,
                name=f"Area {number}",
                cca_code=f"CCA{number}",
                address="1 Road",
                kind="other",
            )
        )
    db.commit()
    refused = _link(shop, linked_up.customer_id, linked_up.copy_id)
    assert (refused.status_code, refused.get_json()["code"]) == (409, "cca_destination_conflict")
    assert len(_customers(db, shop.org_id)) == 2


def test_nothing_is_linked_while_a_sync_runs(db, shop, linked_up, monkeypatch):
    monkeypatch.setattr(customer_identity, "LOCK_WAIT_MS", 50)
    with org_lock(engine, shop.org_id) as taken:
        assert taken
        refused = _link(shop, linked_up.customer_id, linked_up.copy_id)
        undo = shop.client.delete(f"/api/crm/customers/{linked_up.customer_id}/xero-link")
    assert (refused.status_code, refused.get_json()["code"]) == (409, "sync_running")
    assert (undo.status_code, undo.get_json()["code"]) == (409, "sync_running")
    assert len(_customers(db, shop.org_id)) == 2
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200


def test_every_column_that_names_a_customer_moves_with_it(db):
    """A table added later that points at a customer must join REFERENCES, or its rows would be lost."""
    found = db.execute(
        text(
            """SELECT c.conrelid::regclass::text, a.attname FROM pg_constraint c
               JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
               WHERE c.contype = 'f' AND c.confrelid = 'xero_contacts'::regclass"""
        )
    )
    elsewhere = {("crm_customer_links", "contact_id"), ("org_billing", "issuer_contact_id")}  # billing/contacts.py
    assert {tuple(row) for row in found} - elsewhere == set(REFERENCES)


# --- undoing ------------------------------------------------------------------------------------


def test_undo_puts_both_customers_back_with_their_own_records(db, shop, xero, linked_up):
    db.add(CRMNote(org_id=shop.org_id, contact_id=linked_up.copy_id, content="Pays late"))
    db.commit()
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    # After the link: one more Xero sale, and a note on the customer.
    xero.invoices.append(remote_invoice(linked_up.remote, [remote_line("Freight", 1)], invoice_number="INV-8"))
    sync(db, shop.org_id)
    db.add(CRMNote(org_id=shop.org_id, contact_id=linked_up.customer_id, content="Since the link"))
    db.commit()

    resp = shop.client.delete(f"/api/crm/customers/{linked_up.customer_id}/xero-link")
    assert resp.status_code == 200, resp.get_json()
    customer, copy = _customers(db, shop.org_id)
    assert (customer.id, customer.name, customer.xero_contact_id) == (linked_up.customer_id, "Corner Store", None)
    assert (customer.account_number, customer.sync_to_xero) == (None, False)
    assert (copy.id, copy.name, copy.source) == (linked_up.copy_id, "Corner Store Ltd", "xero")
    assert copy.xero_contact_id == linked_up.remote.contact_id
    assert _invoice_owners(db, shop.org_id) == {"BZ-0001": customer.id, "INV-7": copy.id, "INV-8": copy.id}
    notes = {n.content: n.contact_id for n in db.query(CRMNote).filter_by(org_id=shop.org_id)}
    assert notes == {"Likes the pink one": customer.id, "Pays late": copy.id, "Since the link": customer.id}

    again = shop.client.delete(f"/api/crm/customers/{linked_up.customer_id}/xero-link")
    assert (again.status_code, again.get_json()["code"]) == (409, "not_linked")
    # A sync keeps them apart, and they can be linked again.
    sync(db, shop.org_id)
    assert len(_customers(db, shop.org_id)) == 2
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200


def test_undo_keeps_a_detail_changed_since_the_link(db, shop, linked_up):
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    url = f"/api/crm/customers/{linked_up.customer_id}"
    assert shop.client.patch(url, json={"email_address": "new@corner.example"}).status_code == 200
    assert shop.client.delete(f"{url}/xero-link").status_code == 200
    customer = _customers(db, shop.org_id)[0]
    assert (customer.name, customer.email_address) == ("Corner Store", "new@corner.example")


# --- invoicing a customer Xero doesn't have -----------------------------------------------------


def _create_invoice(shop, customer_id, key):
    return shop.client.post(
        f"/api/crm/customers/{customer_id}/invoices",
        json={
            "invoice_date": sales_today().isoformat(),
            "destination": "xero",
            "line_items": [{"description": "Gin", "quantity": 1, "unit_amount": 10}],
        },
        headers={"Idempotency-Key": key},
    )


def test_an_invoice_stopped_for_a_missing_link_resumes_with_the_same_key(shop, xero, linked_up):
    key = str(uuid4())
    stopped = _create_invoice(shop, linked_up.customer_id, key)
    assert (stopped.status_code, stopped.get_json()["code"]) == (409, "customer_link_required")
    offered = {a["action"]: a for a in stopped.get_json()["actions"]}
    assert offered["link_xero_contact"]["available"] and offered["create_xero_contact"]["available"]
    resp = shop.client.post(offered["link_xero_contact"]["url"], json={"xero_customer_id": str(linked_up.copy_id)})
    assert resp.status_code == 200, resp.get_json()
    done = _create_invoice(shop, linked_up.customer_id, key)
    assert done.status_code == 201, done.get_json()
    assert [i["contact_xero_id"] for i in xero.created_invoices] == [linked_up.remote.contact_id]


def test_creating_the_contact_in_xero_stops_for_a_possible_match(shop, xero, linked_up):
    url = f"/api/crm/customers/{linked_up.customer_id}/xero-create"
    stopped = shop.client.post(url, json={})
    assert (stopped.status_code, stopped.get_json()["code"]) == (409, "possible_matches")
    assert stopped.get_json()["matches"][0]["id"] == str(linked_up.copy_id)
    assert xero.create_contact_calls == []
    assert shop.client.post(url, json={"confirm_new": True}).status_code == 200
    assert shop.client.post(url, json={"confirm_new": True}).status_code == 200
    assert len(xero.create_contact_calls) == 1
    assert _create_invoice(shop, linked_up.customer_id, str(uuid4())).status_code == 201


@pytest.mark.parametrize("synced_between", [False, True])
def test_a_lost_reply_never_makes_a_second_contact(db, shop, xero, linked_up, synced_between):
    new = XeroContact(org_id=shop.org_id, source="bize", name="Harbour Bar")
    db.add(new)
    db.commit()
    new_id = new.id
    url = f"/api/crm/customers/{new_id}/xero-create"
    xero.lose_replies = 1
    lost = shop.client.post(url, json={})
    assert (lost.status_code, lost.get_json()["code"]) == (409, "xero_create_failed")
    if synced_between:  # the contact Xero made has already come in as a customer of its own
        sync(db, shop.org_id)
        assert sum(c.name == "Harbour Bar" for c in _customers(db, shop.org_id)) == 2
    retried = shop.client.post(url, json={"confirm_new": True})
    assert retried.status_code == 200, retried.get_json()
    sync(db, shop.org_id)
    assert [c.id for c in _customers(db, shop.org_id) if c.name == "Harbour Bar"] == [new_id]
    assert len(xero.created_contacts) == 1


# --- another Xero organisation ------------------------------------------------------------------


def test_a_customer_keeps_its_contact_in_each_xero_organisation(db, shop, xero, linked_up, monkeypatch):
    note = XeroCreditNote(
        org_id=shop.org_id,
        xero_credit_note_id=str(uuid4()),
        xero_tenant_id=xero.tenant_id,
        xero_contact_id=linked_up.remote.contact_id,
        status="AUTHORISED",
        total=1,
        currency="NZD",
    )
    db.add(note)
    db.commit()
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    second = ScriptedXero(name="Second Org").install(monkeypatch)
    theirs = remote_contact("Corner Store", email_address="hello@corner.example")
    second.contacts.append(theirs)
    second.connect(db, shop.org_id)

    # The first organisation's contact is no use to the second: say so rather than send its id.
    stopped = _create_invoice(shop, linked_up.customer_id, str(uuid4()))
    assert (stopped.status_code, stopped.get_json()["code"]) == (409, "customer_link_required")
    ContactSyncService(db).update_contact(shop.org_id, linked_up.customer_id, {"first_name": "Sam"})
    sync(db, shop.org_id)
    copy_id = db.query(XeroContact).filter_by(org_id=shop.org_id, xero_contact_id=theirs.contact_id).one().id
    assert _link(shop, linked_up.customer_id, copy_id).status_code == 200
    (customer,) = _customers(db, shop.org_id)
    assert (customer.xero_tenant_id, customer.xero_contact_id) == (second.tenant_id, theirs.contact_id)
    db.refresh(note)
    assert note.contact_id == linked_up.customer_id, "the earlier organisation's credit stays with the customer"
    assert second.updated_contacts == []
    # A return against the earlier organisation's sale and credit still finds the customer.
    sale = db.query(XeroInvoice).filter_by(org_id=shop.org_id, invoice_number="INV-7").one()
    assert _customer_identity(db, shop.org_id, sale.xero_invoice_id, note) == (
        linked_up.customer_id,
        linked_up.remote.contact_id,
    )

    # Back to the first organisation: the same customer again, not a new one.
    xero.install(monkeypatch).connect(db, shop.org_id)
    assert _create_invoice(shop, linked_up.customer_id, str(uuid4())).status_code == 201
    assert xero.created_invoices[-1]["contact_xero_id"] == linked_up.remote.contact_id
    sync(db, shop.org_id)
    (customer,) = _customers(db, shop.org_id)
    assert (customer.xero_tenant_id, customer.xero_contact_id) == (xero.tenant_id, linked_up.remote.contact_id)


# --- who may, and whose -------------------------------------------------------------------------


def test_another_organisation_sees_and_changes_nothing(db, shop, linked_up):
    stranger = OrganisationFactory()
    db.commit()
    mine = XeroContact(org_id=stranger.id, source="bize", name="Corner Store", email_address="hello@corner.example")
    db.add(mine)
    db.commit()
    mine_id, client = mine.id, user_client(db, shop.app, stranger)
    url = f"/api/crm/customers/{linked_up.customer_id}"
    assert client.get(f"{url}/xero-matches").status_code == 404
    assert _link(shop, linked_up.customer_id, linked_up.copy_id, client=client).status_code == 404
    assert _link(shop, mine_id, linked_up.copy_id, client=client).status_code == 404
    assert client.post(f"{url}/xero-separate", json={"xero_customer_id": str(linked_up.copy_id)}).status_code == 404
    assert client.post(f"{url}/xero-create", json={}).status_code == 404
    assert client.delete(f"{url}/xero-link").status_code == 404
    assert client.get("/api/crm/customer-matches").get_json()["customers"] == []
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    assert client.get(f"/crm/customers/{linked_up.copy_id}").status_code == 200, "no redirect to another org's id"
    assert len(_customers(db, shop.org_id)) == 1


@pytest.mark.parametrize(
    ("role", "view", "link", "undo"),
    [
        (UserRole.SALES, 200, 200, 403),
        (UserRole.AUDITOR, 200, 403, 403),
        (UserRole.PRODUCTION, 403, 403, 403),
        (UserRole.ADMIN, 200, 200, 200),
    ],
)
def test_who_can_match_link_and_undo(db, shop, linked_up, role, view, link, undo):
    client = user_client(db, shop.app, shop.org, role=role)
    url = f"/api/crm/customers/{linked_up.customer_id}"
    assert client.get(f"{url}/xero-matches").status_code == view
    assert _link(shop, linked_up.customer_id, linked_up.copy_id, client=client).status_code == link
    if link == 403:
        assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    assert client.delete(f"{url}/xero-link").status_code == undo


@pytest.mark.parametrize("bad", ["not-an-id", str(UUID(int=0))])
def test_an_unknown_customer_is_not_found(shop, linked_up, bad):
    assert shop.client.get(f"/api/crm/customers/{bad}/xero-matches").status_code == 404
    assert shop.client.post(f"/api/crm/customers/{bad}/xero-create", json={}).status_code == 404


# --- an organisation that has only ever used Xero -----------------------------------------------


def test_a_xero_only_organisation_is_left_exactly_as_it_was(db, shop, xero):
    """Whistlebird's case: every customer came from Xero. No links, no prompts, the same sends."""
    shop.contact.is_customer = False
    remote = remote_contact("Bar One", email_address="bar@one.example")
    xero.contacts.append(remote)
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    bar = db.query(XeroContact).filter_by(org_id=shop.org_id, xero_contact_id=remote.contact_id).one()
    bar_id = bar.id
    assert shop.client.get("/api/crm/customer-matches").get_json()["customers"] == []
    assert _create_invoice(shop, bar_id, str(uuid4())).status_code == 201
    assert xero.created_invoices[0]["contact_xero_id"] == remote.contact_id
    assert shop.client.patch(f"/api/crm/customers/{bar_id}", json={"first_name": "Sam"}).status_code == 200
    assert xero.updated_contacts == [(remote.contact_id, {"first_name": "Sam", "name": "Bar One"})]
    sync(db, shop.org_id)
    assert db.query(CustomerLink).filter_by(org_id=shop.org_id).count() == 0
    assert db.query(SalesInvoiceRouting).filter_by(org_id=shop.org_id).count() == 0


# --- review of !907 -----------------------------------------------------------------------------


def _elsewhere(action):
    """Run ``action(service)`` on a connection of its own, as another request would."""
    from sqlalchemy.orm import Session

    from app.core.db import engine
    from app.features.crm.services.customer_identity import CustomerIdentityService

    with Session(engine) as other:
        action(CustomerIdentityService(other))


def test_a_link_made_while_xero_creates_the_customer_stands(db, shop, xero, linked_up, monkeypatch):
    real = xero_api_client.XeroAPIClient.create_contact

    def linked_meanwhile(client, fields, *, idempotency_key=None):
        made = real(client, fields, idempotency_key=idempotency_key)
        _elsewhere(lambda service: service.link(shop.org_id, linked_up.customer_id, linked_up.copy_id))
        return made

    monkeypatch.setattr(xero_api_client.XeroAPIClient, "create_contact", linked_meanwhile)
    resp = shop.client.post(f"/api/crm/customers/{linked_up.customer_id}/xero-create", json={"confirm_new": True})
    assert resp.status_code == 200, resp.get_json()
    (customer,) = _customers(db, shop.org_id)
    assert customer.xero_contact_id == linked_up.remote.contact_id


def test_editing_a_contact_while_it_is_linked_answers_with_the_customer(db, shop, linked_up, monkeypatch):
    real = xero_api_client.XeroAPIClient.update_contact

    def linked_meanwhile(client, contact_id, fields):
        _elsewhere(lambda service: service.link(shop.org_id, linked_up.customer_id, linked_up.copy_id))
        return real(client, contact_id, fields)

    monkeypatch.setattr(xero_api_client.XeroAPIClient, "update_contact", linked_meanwhile)
    resp = shop.client.patch(f"/api/crm/customers/{linked_up.copy_id}", json={"first_name": "Sam"})
    assert resp.status_code == 200, resp.get_json()
    (customer,) = _customers(db, shop.org_id)
    assert (customer.id, customer.first_name) == (linked_up.customer_id, "Sam")


def test_undo_is_for_the_connected_xero_organisation(db, shop, xero, linked_up, monkeypatch):
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    second = ScriptedXero(name="Second").install(monkeypatch)
    theirs = remote_contact("Corner Store Two", email_address="two@corner.example")
    second.contacts.append(theirs)
    second.connect(db, shop.org_id)
    sync(db, shop.org_id)
    copy = db.query(XeroContact).filter_by(org_id=shop.org_id, xero_contact_id=theirs.contact_id).one().id
    assert _link(shop, linked_up.customer_id, copy).status_code == 200
    xero.install(monkeypatch).connect(db, shop.org_id)
    sync(db, shop.org_id)

    assert shop.client.delete(f"/api/crm/customers/{linked_up.customer_id}/xero-link").status_code == 200
    db.expire_all()
    customer = db.get(XeroContact, linked_up.customer_id)
    assert customer.name == "Corner Store"
    assert customer.xero_contact_id == theirs.contact_id, "the other organisation's link stays"
    assert db.get(XeroContact, linked_up.copy_id).xero_contact_id == linked_up.remote.contact_id


def test_an_edit_kept_in_biz_e_survives_a_sync_until_it_is_sent(db, shop, xero, linked_up):
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    url = f"/api/crm/customers/{linked_up.customer_id}"
    assert shop.client.patch(url, json={"email_address": "new@corner.example"}).status_code == 200
    linked_up.remote.first_name = "Alex"
    sync(db, shop.org_id)
    (customer,) = _customers(db, shop.org_id)
    assert customer.email_address == "new@corner.example"
    assert customer.first_name == "Alex", "a detail nobody changed here still comes from Xero"

    # Sending customers to Xero again sends the edit, and Xero's details win from then on.
    assert shop.client.put(f"{url}/xero-sync", json={"sync_to_xero": True}).status_code == 200
    db.expire_all()
    assert db.get(XeroContact, linked_up.customer_id).xero_kept_fields is None
    linked_up.remote.email_address = "later@corner.example"
    sync(db, shop.org_id)
    assert _customers(db, shop.org_id)[0].email_address == "later@corner.example"


def test_undo_restores_customer_and_supplier_flags(db, shop, linked_up):
    db.get(XeroContact, linked_up.customer_id).is_customer = False
    db.get(XeroContact, linked_up.copy_id).is_supplier = True
    db.commit()
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    db.expire_all()
    linked = db.get(XeroContact, linked_up.customer_id)
    assert (linked.is_customer, linked.is_supplier) == (True, True)
    assert shop.client.delete(f"/api/crm/customers/{linked_up.customer_id}/xero-link").status_code == 200
    db.expire_all()
    customer = db.get(XeroContact, linked_up.customer_id)
    assert (customer.is_customer, customer.is_supplier) == (False, False)


def test_the_review_compares_only_customers_that_share_a_detail(db, shop, xero, linked_up, monkeypatch):
    for number in range(40):
        db.add(XeroContact(org_id=shop.org_id, source="bize", name=f"Shop {number}"))
        db.add(
            XeroContact(
                org_id=shop.org_id,
                source="xero",
                name=f"Bar {number}",
                xero_contact_id=str(uuid4()),
                xero_tenant_id=xero.tenant_id,
            )
        )
    db.commit()
    real, calls = customer_identity.compare, []
    monkeypatch.setattr(customer_identity, "compare", lambda a, b: calls.append(1) or real(a, b))
    body = shop.client.get("/api/crm/customer-matches").get_json()
    assert [row["name"] for row in body["customers"]] == ["Corner Store"]
    assert len(calls) == 1


# --- customers billed for a Biz-E plan ----------------------------------------------------------


@pytest.fixture
def billed(db):
    """``billed(contact_id)``: another organisation, billed as that contact."""
    from app.core.db.models.organisation import Organisation
    from app.core.security.tenant_scope import tenant_scope
    from app.features.billing.models import OrgBilling

    made = []

    def make(contact_id):
        org = Organisation(name=f"Billed {uuid4().hex[:8]}")
        db.add(org)
        db.flush()
        made.append(org.id)
        with tenant_scope(org.id):
            db.add(OrgBilling(org_id=org.id, issuer_contact_id=contact_id))
            db.commit()
        return org.id

    yield make
    db.rollback()
    for org_id in made:
        db.execute(text("DELETE FROM organisations WHERE id = :id"), {"id": org_id})
    db.commit()


def _billed_as(db, org_id):
    return db.execute(text("SELECT issuer_contact_id FROM org_billing WHERE org_id = :id"), {"id": org_id}).scalar()


def test_a_billed_contact_keeps_its_customer_through_link_and_undo(db, shop, linked_up, billed):
    org_id = billed(linked_up.copy_id)
    other = billed(None)
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    assert _billed_as(db, org_id) == linked_up.customer_id
    # A plan invoice made since the link belongs to the billed customer; another Biz-E invoice doesn't.
    body = {
        "invoice_date": sales_today().isoformat(),
        "line_items": [{"description": "Plan", "quantity": "1", "unit_amount": "10"}],
    }
    drafts = BizeInvoiceService(db)
    plan, own = (drafts.create_draft(shop.org_id, linked_up.customer_id, body, None).id for _ in range(2))
    db.execute(
        text(
            "INSERT INTO org_billing_invoices (org_id, period_start, period_end, invoice_id, created_at)"
            " VALUES (:org, '2026-12-01', '2026-12-31', :invoice, now())"
        ),
        {"org": org_id, "invoice": plan},
    )
    db.commit()

    assert shop.client.delete(f"/api/crm/customers/{linked_up.customer_id}/xero-link").status_code == 200
    db.expire_all()
    assert _billed_as(db, org_id) == linked_up.copy_id
    assert _billed_as(db, other) is None
    assert db.get(XeroInvoice, plan).contact_id == linked_up.copy_id
    assert db.get(XeroInvoice, own).contact_id == linked_up.customer_id


def test_two_billed_customers_are_never_joined(db, shop, linked_up, billed):
    first, second = billed(linked_up.customer_id), billed(linked_up.copy_id)
    resp = _link(shop, linked_up.customer_id, linked_up.copy_id)
    assert (resp.status_code, resp.get_json()["code"]) == (409, "billing_conflict")
    assert (_billed_as(db, first), _billed_as(db, second)) == (linked_up.customer_id, linked_up.copy_id)
    assert len(_customers(db, shop.org_id)) == 2


def test_another_organisation_cannot_reach_a_billing_row(db, shop, linked_up, billed):
    from app.features.billing.contacts import lock_billed

    org_id = billed(linked_up.copy_id)
    assert lock_billed(db, shop.org_id, [linked_up.copy_id]) == {linked_up.copy_id: org_id}
    assert lock_billed(db, org_id, [linked_up.copy_id]) == {}
    db.rollback()


# --- two Xero organisations, undone one at a time -----------------------------------------------


@pytest.fixture
def linked_twice(db, shop, xero, linked_up, monkeypatch):
    """Corner Store linked to its contact in the first Xero organisation, then in a second one."""
    assert _link(shop, linked_up.customer_id, linked_up.copy_id).status_code == 200
    second = ScriptedXero(name="Second").install(monkeypatch)
    second.contacts.append(remote_contact("Corner Store Two", email_address="two@corner.example"))
    second.connect(db, shop.org_id)
    sync(db, shop.org_id)
    copy = db.query(XeroContact).filter_by(org_id=shop.org_id, xero_contact_id=second.contacts[0].contact_id).one()
    assert _link(shop, linked_up.customer_id, copy.id).status_code == 200

    def switch(to):
        to.install(monkeypatch).connect(db, shop.org_id)

    def undo():
        resp = shop.client.delete(f"/api/crm/customers/{linked_up.customer_id}/xero-link")
        assert resp.status_code == 200, resp.get_json()

    return SimpleNamespace(first=xero, second=second, switch=switch, undo=undo, id=linked_up.customer_id)


@pytest.mark.parametrize("undone", ["second", "first"])
def test_an_edit_survives_undoing_one_of_two_links(db, shop, linked_twice, undone):
    resp = shop.client.patch(f"/api/crm/customers/{linked_twice.id}", json={"email_address": "mine@corner.example"})
    assert resp.status_code == 200, resp.get_json()
    other = "first" if undone == "second" else "second"
    linked_twice.switch(getattr(linked_twice, undone))
    linked_twice.undo()
    linked_twice.switch(getattr(linked_twice, other))
    sync(db, shop.org_id)
    db.expire_all()
    assert db.get(XeroContact, linked_twice.id).email_address == "mine@corner.example"


@pytest.mark.parametrize("undone", ["second", "first"])
def test_an_edit_whose_send_failed_survives_undoing_one_of_two_links(db, shop, linked_twice, undone):
    customer = db.get(XeroContact, linked_twice.id)
    customer.phone_number, customer.xero_push_status, customer.xero_push_error = "021 555 999", "failed", "Xero is down"
    db.commit()
    other = "first" if undone == "second" else "second"
    linked_twice.switch(getattr(linked_twice, undone))
    linked_twice.undo()
    linked_twice.switch(getattr(linked_twice, other))
    getattr(linked_twice, other).contacts[0].phones = []
    sync(db, shop.org_id)
    db.expire_all()
    customer = db.get(XeroContact, linked_twice.id)
    assert (customer.phone_number, customer.xero_push_status) == ("021 555 999", "failed")


@pytest.mark.parametrize("order", [("first", "second"), ("second", "first")])
def test_undoing_both_links_gives_the_customer_back_as_it_was(db, shop, linked_twice, order):
    for name in order:
        linked_twice.switch(getattr(linked_twice, name))
        linked_twice.undo()
    db.expire_all()
    customer = db.get(XeroContact, linked_twice.id)
    assert (customer.name, customer.email_address, customer.xero_contact_id) == (
        "Corner Store",
        "hello@corner.example",
        None,
    )


def test_creating_in_xero_never_holds_a_customer_while_it_waits_for_its_billing(db, shop, linked_up, billed):
    """Issuing a plan invoice locks the billing, then needs the customer. Taking them the other way round
    would deadlock."""

    billed_org = billed(linked_up.customer_id)
    done = threading.Event()

    def create():
        with Session(engine) as session, shop.app.app_context():
            contact = session.get(XeroContact, linked_up.customer_id)
            ContactSyncService(session)._push(shop.org_id, contact)
        done.set()

    with Session(engine) as issuing:
        issuing.execute(text("SELECT 1 FROM org_billing WHERE org_id = :id FOR UPDATE"), {"id": billed_org})
        worker = threading.Thread(target=create)
        worker.start()
        assert not done.wait(3), "creating waits for the billing"
        issuing.execute(text("SET LOCAL lock_timeout = '2s'"))
        issuing.execute(text("SELECT 1 FROM xero_contacts WHERE id = :id FOR KEY SHARE"), {"id": linked_up.customer_id})
        issuing.commit()
    worker.join(20)
    assert done.is_set()
