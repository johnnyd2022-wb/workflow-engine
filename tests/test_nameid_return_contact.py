"""wb NAMEID-RETURN-CONTACT: a customer return finds its customer by Xero ContactID, never by name.

Audit `.agents/reports/audit/name-as-id-2026-12.md` F4: `_contact_for` matched
`XeroContact.name == credit_note.contact` and took the lowest UUID, so with two customers of one
name the return landed in the wrong customer's history and recall list.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from app.core.db.models.api_idempotency_key import ApiIdempotencyKey
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.repositories.organisation_repo import OrganisationRepository
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.services import credit_note_returns, sales_returns
from app.features.crm.services import xero_api_client as xero_api_client_module
from app.features.crm.services.xero_sync_service import XeroSyncService
from tests import test_crm as crm_fixtures
from tests.test_crm_contact_sync import _connect
from tests.test_sales_returns import TODAY, cleanup, credited  # noqa: F401  (fixtures)

db = crm_fixtures.db
org = crm_fixtures.org
user = crm_fixtures.user
app_client = crm_fixtures.app_client

TWIN = "Harbour Liquor"


@pytest.fixture(autouse=True)
def cleanup_contacts(db, org):
    yield
    db.rollback()
    db.query(ApiIdempotencyKey).filter_by(org_id=org.id).delete(synchronize_session=False)
    db.query(SalesReturn).filter(SalesReturn.org_id == org.id).delete(synchronize_session=False)
    db.query(XeroInvoice).filter(XeroInvoice.org_id == org.id).delete(synchronize_session=False)
    db.query(XeroContact).filter(XeroContact.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def _contact(db, org_id, name=TWIN, *, contact_id=None, xero_id="auto", email=None, status="ACTIVE"):
    row = XeroContact(
        id=contact_id or uuid4(),
        org_id=org_id,
        xero_contact_id=f"xc-{uuid4()}" if xero_id == "auto" else xero_id,
        source="xero" if xero_id else "bize",
        name=name,
        email_address=email,
        contact_status=status,
    )
    db.add(row)
    db.commit()
    return row


def _twins(db, org_id):
    """Two customers with one name; the wanted one has the *higher* UUID, so the old
    lowest-UUID-by-name lookup picks the other."""
    low = _contact(db, org_id, contact_id=UUID(int=uuid4().int & ~(1 << 127)), email="shop@harbour.example")
    high = _contact(
        db, org_id, contact_id=UUID(int=uuid4().int | (1 << 127)), email="bar@harbour.example", status="ARCHIVED"
    )
    assert low.id < high.id
    return low, high


def _record(db, org_id, credited, **kw):  # noqa: F811
    ret = sales_returns.record_return(
        db,
        org_id,
        None,
        condition="resaleable",
        quantity="1",
        received_on=TODAY,
        credit_note_line_id=credited["line"].id,
        **kw,
    )
    db.commit()
    return ret


def _qty(db, item_id):
    db.expire_all()
    return db.get(InventoryItem, item_id).quantity


# --- identity -------------------------------------------------------------------------------------


def test_two_customers_with_one_name_resolve_by_contact_id(db, org, credited):  # noqa: F811
    low, high = _twins(db, org.id)
    note = credited["note"]
    note.contact, note.xero_contact_id = TWIN, high.xero_contact_id
    db.commit()

    ret = _record(db, org.id, credited)

    assert ret.contact_id == high.id  # the old name lookup returned low.id


def test_a_note_without_contact_id_waits_for_a_person_to_choose(db, org, credited):  # noqa: F811
    low, high = _twins(db, org.id)
    credited["note"].contact = TWIN
    db.commit()
    before = _qty(db, credited["lot"].id)

    with pytest.raises(sales_returns.ReturnNeedsCustomerError) as refused:
        _record(db, org.id, credited)
    db.rollback()

    # Nothing guessed, nothing recorded, no stock moved.
    assert db.query(SalesReturn).filter(SalesReturn.org_id == org.id).count() == 0
    assert _qty(db, credited["lot"].id) == before
    choices = refused.value.choices
    labels = [c["label"] for c in choices]
    assert {c["id"] for c in choices} >= {str(low.id), str(high.id)}
    assert len(set(labels)) == len(labels)  # told apart
    assert all(str(low.id) not in label and str(high.id) not in label for label in labels)
    assert f"{TWIN} · shop@harbour.example" in labels
    assert f"{TWIN} · bar@harbour.example · archived in Xero" in labels

    ret = _record(db, org.id, credited, contact_id=high.id)
    assert ret.contact_id == high.id


def test_a_single_name_match_is_never_taken_without_a_pick(db, org, credited):  # noqa: F811
    _contact(db, org.id)
    credited["note"].contact = TWIN
    db.commit()

    with pytest.raises(sales_returns.ReturnNeedsCustomerError):
        _record(db, org.id, credited)


def test_the_api_refuses_an_unresolved_customer_and_offers_the_choices(db, org, credited, app_client):  # noqa: F811
    low, high = _twins(db, org.id)
    _contact(db, org.id, "Aardvark Wines")
    credited["note"].contact = TWIN
    db.commit()
    body = {"credit_note_line_id": str(credited["line"].id), "condition": "resaleable", "quantity": "1"}

    refused = app_client.post("/api/crm/returns", json=body)
    assert refused.status_code == 409
    payload = refused.get_json()
    assert payload["needs_customer"] is True
    assert {c["id"] for c in payload["customer_choices"]} >= {str(low.id), str(high.id)}

    pending = app_client.get("/api/crm/returns/pending").get_json()["items"]
    (item,) = [i for i in pending if i["line_id"] == str(credited["line"].id)]
    assert item["needs_customer"] is True
    # Customers whose name reads like the note's come first (the person still chooses).
    first_two = item["customer_choices"][:2]
    assert {c["id"] for c in first_two} == {str(low.id), str(high.id)}
    assert all(c["matches_credit_note"] for c in first_two)
    assert any(c["label"] == "Aardvark Wines" for c in item["customer_choices"][2:])

    made = app_client.post("/api/crm/returns", json={**body, "contact_id": str(low.id)})
    assert made.status_code == 201
    assert made.get_json()["return"]["contact_id"] == str(low.id)


def test_a_pick_that_contradicts_the_contact_id_is_refused(db, org, credited):  # noqa: F811
    low, high = _twins(db, org.id)
    credited["note"].contact, credited["note"].xero_contact_id = TWIN, high.xero_contact_id
    db.commit()

    with pytest.raises(sales_returns.ReturnError, match="isn't the customer"):
        _record(db, org.id, credited, contact_id=low.id)


def _invoice(db, org_id, contact, invoice_id="inv-1"):
    db.add(
        XeroInvoice(
            org_id=org_id,
            xero_invoice_id=invoice_id,
            xero_tenant_id="tenant",
            contact_id=contact.id,
            xero_contact_id=contact.xero_contact_id,
        )
    )


def test_sale_customer_conflicting_with_the_credit_is_refused(db, org, credited):  # noqa: F811
    sale_customer, credit_customer = _twins(db, org.id)
    _invoice(db, org.id, sale_customer)
    credited["note"].xero_contact_id = credit_customer.xero_contact_id
    db.commit()
    lot_id = credited["lot"].id
    before = _qty(db, lot_id)

    with pytest.raises(sales_returns.ReturnConflictError, match="different customers"):
        _record(db, org.id, credited)
    db.rollback()
    assert _qty(db, lot_id) == before
    assert db.query(SalesReturn).filter_by(org_id=org.id).count() == 0


def test_invoice_only_return_does_not_use_a_contact_from_another_xero_connection(db, org, credited):  # noqa: F811
    contact = _contact(db, org.id)
    contact.xero_tenant_id = "different-connection"
    _invoice(db, org.id, contact)
    db.commit()

    ret = sales_returns.record_return(
        db,
        org.id,
        None,
        condition="resaleable",
        quantity="1",
        received_on=TODAY,
        allocation_id=credited["allocation"].id,
    )
    assert ret.contact_id is None
    db.rollback()


def test_incomplete_allocated_invoices_do_not_supply_a_customer(db, org, credited):  # noqa: F811
    contact, _ = _twins(db, org.id)
    _invoice(db, org.id, contact)
    credited["note"].contact = TWIN
    credited["note"].allocated_invoice_ids = ["inv-1", "not-synced"]
    db.commit()

    with pytest.raises(sales_returns.ReturnNeedsCustomerError):
        _record(db, org.id, credited)
    db.rollback()


def test_credit_return_replays_a_successful_partial_write(db, org, credited, app_client):  # noqa: F811
    contact, _ = _twins(db, org.id)
    credited["note"].contact = TWIN
    db.commit()
    payload = {
        "credit_note_line_id": str(credited["line"].id),
        "contact_id": str(contact.id),
        "condition": "resaleable",
        "quantity": "1",
    }
    headers = {"Idempotency-Key": str(uuid4())}
    first = app_client.post("/api/crm/returns", json=payload, headers=headers)
    replay = app_client.post("/api/crm/returns", json=payload, headers=headers)
    assert first.status_code == replay.status_code == 201
    assert replay.get_json() == first.get_json()
    assert replay.headers["Idempotent-Replay"] == "true"
    assert db.query(SalesReturn).filter_by(org_id=org.id).count() == 1


def test_pending_choices_include_later_customers_and_exclude_suppliers(db, org, credited):  # noqa: F811
    customer = _contact(db, org.id, name="Zulu Bottle Shop")
    supplier = _contact(db, org.id, name="Aardvark Supplier")
    supplier.is_customer = False
    supplier.is_supplier = True
    credited["note"].contact = "Old customer name"
    db.add_all(XeroContact(org_id=org.id, name=f"Earlier customer {n}", source="bize") for n in range(201))
    db.commit()

    (item,) = credit_note_returns.pending(db, org.id)["items"]
    assert str(customer.id) in {choice["id"] for choice in item["customer_choices"]}
    with pytest.raises(LookupError, match="Customer not found"):
        _record(db, org.id, credited, contact_id=supplier.id)


def test_a_known_note_does_not_ask(db, org, credited, app_client):  # noqa: F811
    _low, high = _twins(db, org.id)
    credited["note"].contact, credited["note"].xero_contact_id = TWIN, high.xero_contact_id
    db.commit()
    pending = app_client.get("/api/crm/returns/pending").get_json()["items"]
    (item,) = [i for i in pending if i["line_id"] == str(credited["line"].id)]
    assert item["needs_customer"] is False and item["customer_choices"] == []


# --- tenant isolation -----------------------------------------------------------------------------


def test_another_orgs_customer_is_neither_resolved_nor_choosable(db, org, credited):  # noqa: F811
    other = OrganisationRepository(db).create_org(f"Return contact isolation {uuid4()}")
    foreign = _contact(db, other.id)
    try:
        credited["note"].contact, credited["note"].xero_contact_id = TWIN, foreign.xero_contact_id
        db.commit()
        with pytest.raises(sales_returns.ReturnNeedsCustomerError) as refused:
            _record(db, org.id, credited)
        db.rollback()
        assert str(foreign.id) not in {c["id"] for c in refused.value.choices}
        with pytest.raises(LookupError, match="Customer not found"):
            _record(db, org.id, credited, contact_id=foreign.id)
    finally:
        db.rollback()
        db.query(XeroContact).filter(XeroContact.org_id == other.id).delete(synchronize_session=False)
        db.commit()


# --- sync -----------------------------------------------------------------------------------------


def test_sync_stores_the_credit_notes_contact_id(db, org, user, monkeypatch):
    _connect(db, org.id)
    remote = SimpleNamespace(
        credit_note_id=f"cn-{uuid4()}",
        credit_note_number="CN-9",
        type="ACCRECCREDIT",
        status="AUTHORISED",
        contact=SimpleNamespace(name=TWIN, contact_id="5b0c1a2e-0000-4000-8000-00000000c0de"),
        date=date(2026, 10, 12),
        total=Decimal("10"),
        currency_code=SimpleNamespace(value="NZD"),
        updated_date_utc=datetime(2026, 10, 13, tzinfo=UTC),
        sub_total=Decimal("10"),
        total_tax=Decimal("0"),
        allocations=[],
        line_items=[],
    )
    local = _contact(db, org.id, xero_id=None)
    synced_contact_id = remote.contact.contact_id
    xero_contact = SimpleNamespace(
        contact_id=synced_contact_id,
        name=TWIN,
        phones=[],
        addresses=[],
        updated_date_utc=None,
        first_name=None,
        last_name=None,
        email_address=None,
        account_number=None,
        contact_status="ARCHIVED",
        is_customer=True,
        is_supplier=False,
    )
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "get_all_contacts", lambda self, **kw: [xero_contact])
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "get_all_invoices", lambda self, **kw: [])
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "fetch_all_credit_notes", lambda self, **kw: [remote])
    try:
        XeroSyncService(db).full_sync(org.id, user.id)
        note = (
            db.query(XeroCreditNote)
            .filter(XeroCreditNote.org_id == org.id, XeroCreditNote.xero_credit_note_id == remote.credit_note_id)
            .one()
        )
        assert note.xero_contact_id == "5b0c1a2e-0000-4000-8000-00000000c0de"
        assert note.contact == TWIN
        db.refresh(local)
        assert local.xero_contact_id is None
        assert db.query(XeroContact).filter_by(org_id=org.id, xero_contact_id=synced_contact_id).one().id != local.id

        changed = str(uuid4())
        remote.contact.contact_id = changed
        XeroSyncService(db).full_sync(org.id, user.id)
        db.refresh(note)
        assert note.xero_contact_id == changed

        remote.contact.contact_id = None
        XeroSyncService(db).full_sync(org.id, user.id)
        db.refresh(note)
        assert note.xero_contact_id == changed
    finally:
        db.rollback()
        db.query(XeroCreditNote).filter(XeroCreditNote.org_id == org.id).delete(synchronize_session=False)
        db.commit()


# --- legacy data ----------------------------------------------------------------------------------


def test_migration_backfills_only_from_a_stored_contact_id_and_reverses(db):
    from app.core.db.migrations.versions import nameid_return_contact_001 as column
    from app.core.db.migrations.versions import nameid_return_contact_fill_001 as backfill

    def down():
        backfill.downgrade()
        column.downgrade()

    def up():
        column.upgrade()
        backfill.upgrade()

    def stored(conn, org_id):
        return dict(
            conn.execute(
                text("SELECT id, xero_contact_id FROM xero_credit_notes WHERE org_id = :org"), {"org": org_id}
            ).all()
        )

    db.commit()
    org_id = uuid4()
    cases = (
        # key, raw_fields, allocated invoices
        ("raw", '{"contact_id": "xc-raw"}', "[]"),
        ("invoices", "{}", '["i-a", "i-b"]'),
        ("disagree", "{}", '["i-a", "i-c"]'),
        ("name_only", "{}", "[]"),
        ("no_id_on_invoice", "{}", '["i-a", "i-d"]'),
        ("invoice_not_synced", "{}", '["i-a", "i-missing"]'),
        ("another_xero_tenant", "{}", '["i-other"]'),
    )
    notes = {key: uuid4() for key, _raw, _inv in cases}
    with db.bind.connect() as conn:
        transaction = conn.begin()
        try:
            with Operations.context(MigrationContext.configure(conn)):
                down()
                conn.execute(
                    text(
                        "INSERT INTO organisations (id,name,status,created_at,updated_at) "
                        "VALUES (:id,'Return contact migration','ACTIVE',now(),now())"
                    ),
                    {"id": org_id},
                )
                for inv, xc in (("i-a", "xc-1"), ("i-b", "xc-1"), ("i-c", "xc-2"), ("i-d", None), ("i-other", "xc-1")):
                    conn.execute(
                        text(
                            "INSERT INTO xero_invoices (id,org_id,xero_tenant_id,xero_invoice_id,xero_contact_id,"
                            "invoice_type,status,created_at,updated_at) "
                            "VALUES (:id,:org,:tenant,:inv,:xc,'ACCREC','AUTHORISED',now(),now())"
                        ),
                        {
                            "id": uuid4(),
                            "org": org_id,
                            "inv": inv,
                            "xc": xc,
                            "tenant": "other" if inv == "i-other" else "t",
                        },
                    )
                for key, raw, invoices in cases:
                    conn.execute(
                        text(
                            "INSERT INTO xero_credit_notes (id,org_id,xero_credit_note_id,xero_tenant_id,contact,"
                            "status,total,currency,allocated_invoice_ids,raw_fields,last_synced_at,created_at,"
                            "updated_at) VALUES (:id,:org,:xid,'t',:name,'AUTHORISED',0,'NZD',"
                            "CAST(:inv AS jsonb),CAST(:raw AS jsonb),now(),now(),now())"
                        ),
                        {
                            "id": notes[key],
                            "org": org_id,
                            "xid": f"cn-{key}",
                            "name": TWIN,
                            "inv": invoices,
                            "raw": raw,
                        },
                    )
                # Deferred FK checks must fire before the ALTER TABLE.
                conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
                up()
                expected = {notes[key]: None for key in notes}
                expected.update({notes["raw"]: "xc-raw", notes["invoices"]: "xc-1"})
                assert stored(conn, org_id) == expected
                # Re-running the backfill changes nothing.
                backfill.downgrade()
                backfill.upgrade()
                assert stored(conn, org_id) == expected

                # A later sync's value is kept by the backfill's downgrade; only what it wrote is undone.
                conn.execute(
                    text("UPDATE xero_credit_notes SET xero_contact_id = 'xc-synced' WHERE id = :id"),
                    {"id": notes["raw"]},
                )
                backfill.downgrade()
                after = stored(conn, org_id)
                assert after[notes["raw"]] == "xc-synced" and after[notes["invoices"]] is None

                column.downgrade()
                columns = conn.scalar(
                    text(
                        "SELECT count(*) FROM information_schema.columns "
                        "WHERE table_name = 'xero_credit_notes' AND column_name = 'xero_contact_id'"
                    )
                )
                assert columns == 0
                up()
                assert stored(conn, org_id) == expected
        finally:
            transaction.rollback()
