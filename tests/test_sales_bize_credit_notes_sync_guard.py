"""The Xero sync never touches a credit note issued in Biz-E (founder decision 1, SALES-NX-CREDITS).

Every Xero sync path (full, incremental, webhook-triggered via the worker, the full sync's
missing-note cleanup, and the per-line tax backfill) only reads or writes ``source = 'xero'`` credit
notes. Each test sets a trap that only the source filter stops, so removing that filter turns it red:

- upsert: Xero returns a credit note whose CreditNoteID is the Biz-E note's own key. Contrived (Xero
  ids are UUIDs), but it is the one way to prove the upsert never finds a Biz-E row.
- missing-note cleanup and tax backfill: the Biz-E note is given the connected tenant's id (the CHECK
  allows it) and no per-line tax snapshot, so only ``source = 'xero'`` keeps the cleanup from marking it
  DELETED and the backfill from rewriting its snapshot.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.repositories.xero_credit_note_repo import XeroCreditNoteRepository
from app.features.crm.services import xero_api_client as xero_api_client_module
from app.features.crm.services.xero_sync_service import XeroSyncService
from app.features.xero_sync.services.settings import XeroSyncSettings
from app.features.xero_sync.services.worker import XeroSyncWorker
from app.utils.config_loader import config
from tests import test_sales_bize_credit_notes as credits
from tests import test_sales_bize_invoices as invoices
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_credit_notes import _approve, _credit, _sold
from tests.test_sales_bize_invoices import _stock
from tests.test_sales_bize_invoices_sync_guard import TENANT, _connect, _refuse_real_xero

db = invoices.db
shop = credits.shop
xero_calls = invoices.xero_calls


@pytest.fixture
def credited(db, shop, monkeypatch):
    """A Biz-E invoice and a Biz-E credit note approved with no Xero, then Xero connected and scripted.
    Traps set (see above)."""
    invoice = _sold(shop, quantity=3)
    note = _approve(shop, _credit(shop, invoice))

    monkeypatch.undo()  # from here Xero is "connected": the client may be built; every fetch is scripted
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "_get_api_client", _refuse_real_xero)
    _connect(db, shop.org_id)
    row = db.get(XeroCreditNote, UUID(note["id"]))
    row.xero_tenant_id = TENANT  # trap: only the source filter keeps the cleanup and backfill off it
    row.raw_fields = {k: v for k, v in row.raw_fields.items() if k != "line_tax_amounts"}
    db.commit()
    remote = SimpleNamespace(credit_notes=[_remote(row.xero_credit_note_id)])
    for name in ("get_all_contacts", "get_all_invoices"):
        monkeypatch.setattr(xero_api_client_module.XeroAPIClient, name, lambda self, **kw: [])
    monkeypatch.setattr(
        xero_api_client_module.XeroAPIClient, "fetch_all_credit_notes", lambda self, **kw: list(remote.credit_notes)
    )
    monkeypatch.setattr(
        xero_api_client_module.XeroAPIClient,
        "fetch_credit_notes_by_ids",
        lambda self, ids: [_remote(i) for i in ids],
    )
    return SimpleNamespace(
        id=row.id, key=row.xero_credit_note_id, remote=remote, snapshot=_snapshot(db, row.id), stock=_stock(db, shop)
    )


def _remote(credit_note_id):
    """What Xero might say about a credit note with this id: everything different from the Biz-E row."""
    return SimpleNamespace(
        credit_note_id=credit_note_id,
        credit_note_number="XERO-CN-99",
        contact=None,
        type="ACCRECCREDIT",
        status="VOIDED",
        sub_total=1,
        total_tax=0,
        total=1,
        currency_code=None,
        date=datetime(2020, 1, 1, tzinfo=UTC).date(),
        allocations=[],
        updated_date_utc=datetime.now(UTC),
        line_items=[
            SimpleNamespace(
                line_item_id="xero-line",
                description="Something else",
                item_code=None,
                quantity=1,
                unit_amount=1,
                line_amount=1,
                tax_amount=0,
            )
        ],
    )


def _snapshot(db, note_id):
    db.expire_all()
    row = db.get(XeroCreditNote, note_id)
    lines = (
        db.query(
            XeroCreditNoteLine.id,
            XeroCreditNoteLine.line_key,
            XeroCreditNoteLine.description,
            XeroCreditNoteLine.quantity,
            XeroCreditNoteLine.line_amount,
            XeroCreditNoteLine.product_mapping_id,
            XeroCreditNoteLine.is_current,
        )
        .filter(XeroCreditNoteLine.credit_note_id == note_id)
        .all()
    )
    return (
        row.source,
        row.status,
        row.number,
        Decimal(str(row.total)),
        row.date,
        row.contact_id,
        row.invoice_id,
        row.xero_tenant_id,
        json.dumps(row.raw_fields, sort_keys=True),
        sorted(tuple(str(v) for v in line) for line in lines),
    )


def _untouched(db, shop, credited):
    assert _snapshot(db, credited.id) == credited.snapshot
    assert db.query(XeroCreditNote).filter(XeroCreditNote.org_id == shop.org_id).count() == 1, "no row added"
    assert _stock(db, shop) == credited.stock
    month = credits._month_revenue(shop)
    assert month == "20.00", "the credit still comes off revenue"
    assert [p["credit_note_number"] for p in credits._pending(shop)] == ["CN-0001"], "its return still waits"


def test_a_full_sync_never_updates_deletes_or_backfills_a_biz_e_credit_note(db, shop, credited):
    XeroSyncService(db).full_sync(shop.org_id, triggered_by="test")
    _untouched(db, shop, credited)

    credited.remote.credit_notes = []  # Xero no longer lists it: the cleanup must still skip it
    XeroSyncService(db).full_sync(shop.org_id, triggered_by="test")
    _untouched(db, shop, credited)


def test_an_incremental_sync_never_updates_or_backfills_a_biz_e_credit_note(db, shop, credited):
    XeroSyncService(db).incremental_sync(shop.org_id, triggered_by="test")
    _untouched(db, shop, credited)


def test_the_full_syncs_missing_credit_note_cleanup_skips_biz_e_rows(db, shop, credited):
    assert XeroCreditNoteRepository(db).mark_missing_as_deleted(shop.org_id, TENANT, set()) == 0
    db.commit()
    _untouched(db, shop, credited)


def test_the_tax_backfill_never_reads_or_rewrites_a_biz_e_credit_note(db, shop, credited):
    repo = XeroCreditNoteRepository(db)
    assert repo.missing_line_tax_snapshots(shop.org_id, TENANT) == []
    assert repo.update_missing_line_tax_snapshot(shop.org_id, credited.id, {"line_tax_amounts": {}}) is False
    assert repo.mark_line_tax_unavailable(shop.org_id, [credited.id]) == 0
    db.commit()
    _untouched(db, shop, credited)


def test_the_sync_upsert_never_finds_a_biz_e_credit_note(db, shop, credited):
    with pytest.raises(Exception), db.begin_nested():  # noqa: B017 - the insert collides on the key
        XeroCreditNoteRepository(db).upsert(shop.org_id, TENANT, credited.key, status="VOIDED", total=1)
        db.flush()
    db.commit()
    _untouched(db, shop, credited)


def test_a_webhook_triggered_sync_never_updates_a_biz_e_credit_note(db, shop, credited, monkeypatch):
    from app.api.app_factory import create_app
    from app.features.xero_sync import webhook

    key = str(uuid4())
    monkeypatch.setenv(f"XERO_WEBHOOK_KEY_{config.environment.upper()}", key)
    monkeypatch.setattr(webhook.limiter, "enabled", False)
    monkeypatch.delenv("BIZE_XERO_SYNC_ENABLED", raising=False)
    raw = json.dumps(
        {
            "events": [
                {"eventCategory": "INVOICE", "eventType": "UPDATE", "tenantId": TENANT, "tenantType": "ORGANISATION"}
            ]
        }
    ).encode()
    signature = base64.b64encode(hmac.new(key.encode(), raw, hashlib.sha256).digest()).decode()
    client = create_app().test_client()
    resp = client.post(
        "https://localhost/webhooks/xero",
        data=raw,
        content_type="application/json",
        headers={"X-Xero-Signature": signature},
    )
    assert resp.status_code == 200

    outcomes = XeroSyncWorker(settings=XeroSyncSettings(enabled=True)).run_pending(org_ids=[shop.org_id])
    assert outcomes, "the webhook queued a sync and the worker ran it"
    _untouched(db, shop, credited)
