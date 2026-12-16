"""The Xero sync never touches an invoice issued in Biz-E (founder decision 1, 2026-12-16).

Every Xero sync path (full, incremental, webhook-triggered via the worker, and the full sync's
missing-invoice cleanup) only reads, writes, deletes or re-matches ``source = 'xero'`` rows. Each test
sets a trap that only the source filter stops, so removing that filter turns it red:

- upsert: Xero returns an invoice whose InvoiceID is the Biz-E invoice's own key. Contrived (Xero ids
  are UUIDs), but it is the one way to prove the upsert never finds a Biz-E row.
- missing-invoice cleanup: the Biz-E row is given the connected tenant's id (the CHECK allows it), so
  only ``source = 'xero'`` keeps it from being marked DELETED.
- matching: the product's pack size changes after approval. A re-match would take more stock; the
  sync's reconcile must leave Biz-E lines alone.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services import xero_api_client as xero_api_client_module
from app.features.crm.services.xero_sync_service import XeroSyncService
from app.features.xero_sync.services.settings import XeroSyncSettings
from app.features.xero_sync.services.worker import XeroSyncWorker
from app.utils.config_loader import config
from tests import test_sales_bize_invoices as invoices
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_invoices import _allocations, _draft, _line, _stock

db = invoices.db
shop = invoices.shop
xero_calls = invoices.xero_calls

TENANT = str(uuid4())


@pytest.fixture
def approved(db, shop, monkeypatch):
    """A Biz-E invoice approved with no Xero, then Xero connected and scripted. Traps set (see above)."""
    invoice = _draft(shop, lines=[_line(shop, quantity=3)])
    resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/approve")
    assert resp.status_code == 200, resp.get_json()

    monkeypatch.undo()  # from here Xero is "connected": the client may be built; every fetch is scripted
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "_get_api_client", _refuse_real_xero)
    _connect(db, shop.org_id)
    row = db.get(XeroInvoice, UUID(invoice["id"]))
    row.xero_tenant_id = TENANT  # trap: only the source filter now keeps the cleanup off this row
    shop.mapping.units_per_line = 2  # trap: a re-match would take twice the stock
    # A Biz-E line is matched at the pack size it recorded (!852 re-check), not the mapping's: record 2
    # too, so the line's batches no longer answer it and any re-match really does take twice the stock.
    for line in db.query(XeroInvoiceLineItem).filter(XeroInvoiceLineItem.invoice_id == row.id):
        line.units_per_line = 2
    db.commit()
    remote = SimpleNamespace(invoices=[_remote(row.xero_invoice_id)])
    for name, value in (("get_all_contacts", []), ("fetch_all_credit_notes", [])):
        monkeypatch.setattr(xero_api_client_module.XeroAPIClient, name, lambda self, _v=value, **kw: list(_v))
    monkeypatch.setattr(
        xero_api_client_module.XeroAPIClient, "get_all_invoices", lambda self, **kw: list(remote.invoices)
    )
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "fetch_credit_notes_by_ids", lambda self, ids: [])
    return SimpleNamespace(
        id=row.id,
        key=row.xero_invoice_id,
        remote=remote,
        snapshot=_snapshot(db, row.id),
        allocations=_allocations(db, shop.org_id),
        stock=_stock(db, shop),
    )


def _refuse_real_xero(self):
    raise AssertionError("a test tried to reach the real Xero API")


def _connect(db, org_id):
    from app.features.crm.repositories.xero_token_repo import XeroTokenRepository
    from app.features.crm.services.xero_oauth_service import XeroOAuthService

    XeroOAuthService(db).store_tokens(
        org_id,
        {"access_token": "fake", "refresh_token": "fake", "expires_in": 1800, "scope": "accounting.invoices"},
        {"tenantId": TENANT, "tenantName": "Fake Tenant", "tenantType": "ORGANISATION"},
    )
    XeroTokenRepository(db).get(org_id).expires_at = datetime.now(UTC) + timedelta(hours=1)
    db.commit()


def _remote(invoice_id):
    """What Xero might say about an invoice with this id: everything different from the Biz-E row."""
    return SimpleNamespace(
        invoice_id=invoice_id,
        contact=None,
        invoice_number="XERO-99",
        reference="from Xero",
        type="ACCREC",
        status="VOIDED",
        sub_total=1,
        total_tax=0,
        total=1,
        amount_due=0,
        amount_paid=0,
        currency_code=None,
        date=datetime(2020, 1, 1, tzinfo=UTC).date(),
        due_date=None,
        fully_paid_on_date=None,
        updated_date_utc=datetime.now(UTC),
        line_items=[
            SimpleNamespace(
                line_item_id="xero-line",
                description="Something else",
                item_code=None,
                quantity=1,
                unit_amount=1,
                line_amount=1,
                account_code="200",
                tax_type="NONE",
                tax_amount=0,
                discount_rate=None,
                tracking=None,
            )
        ],
    )


def _snapshot(db, invoice_id):
    db.expire_all()
    row = db.get(XeroInvoice, invoice_id)
    lines = (
        db.query(XeroInvoiceLineItem.id, XeroInvoiceLineItem.description, XeroInvoiceLineItem.quantity)
        .filter(XeroInvoiceLineItem.invoice_id == invoice_id)
        .all()
    )
    return (
        row.source,
        row.status,
        row.invoice_number,
        row.reference,
        Decimal(str(row.total)),
        row.date,
        row.xero_tenant_id,
        sorted(tuple(line) for line in lines),
    )


def _untouched(db, shop, approved):
    assert _snapshot(db, approved.id) == approved.snapshot
    assert db.query(XeroInvoice).filter(XeroInvoice.org_id == shop.org_id).count() == 1, "no row added"
    assert _allocations(db, shop.org_id) == approved.allocations, "its stock match is the sync's to leave alone"
    assert _stock(db, shop) == approved.stock


def test_a_full_sync_never_updates_deletes_or_rematches_a_biz_e_invoice(db, shop, approved):
    XeroSyncService(db).full_sync(shop.org_id, triggered_by="test")
    _untouched(db, shop, approved)

    approved.remote.invoices = []  # Xero no longer lists it: the cleanup must still skip it
    XeroSyncService(db).full_sync(shop.org_id, triggered_by="test")
    _untouched(db, shop, approved)


def test_an_incremental_sync_never_updates_or_rematches_a_biz_e_invoice(db, shop, approved):
    XeroSyncService(db).incremental_sync(shop.org_id, triggered_by="test")
    _untouched(db, shop, approved)


def test_the_full_syncs_missing_invoice_cleanup_skips_biz_e_rows(db, shop, approved):
    from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository

    assert XeroInvoiceRepository(db).mark_missing_as_deleted(shop.org_id, TENANT, set()) == 0
    db.commit()
    _untouched(db, shop, approved)


def test_a_webhook_triggered_sync_never_updates_or_rematches_a_biz_e_invoice(db, shop, approved, monkeypatch):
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
    _untouched(db, shop, approved)


def test_a_users_rerun_of_matching_does_include_biz_e_invoices(db, shop, approved):
    """The guard is the sync's only: "re-run matching" by a person re-matches Biz-E lines too (G8)."""
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    SalesTraceabilityService(db).reconcile_org(shop.org_id)
    db.commit()
    assert _stock(db, shop) == [Decimal("0"), Decimal("19")], "re-matched at 2 a line: 6 units, oldest first"


def test_a_sync_never_confirms_a_biz_e_lines_overdue_review(db, shop, approved):
    """Hybrid review (plan 1.1): a sync auto-confirms overdue pending matches, but only Xero's. A Biz-E
    line waiting for review stays waiting for a person, however long overdue (cross-review !845)."""
    from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation

    def statuses():
        db.expire_all()
        return {
            a.status
            for a in db.query(SalesFifoAllocation).filter(
                SalesFifoAllocation.org_id == shop.org_id, SalesFifoAllocation.xero_invoice_id == approved.key
            )
        }

    for allocation in db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == shop.org_id):
        allocation.status = "pending_review"
        allocation.review_due_at = datetime.now(UTC) - timedelta(days=30)
    db.commit()
    assert statuses() == {"pending_review"}

    XeroSyncService(db).incremental_sync(shop.org_id, triggered_by="test")
    assert statuses() == {"pending_review"}, "the sync confirmed a Biz-E line's review"
    XeroSyncService(db).full_sync(shop.org_id, triggered_by="test")
    assert statuses() == {"pending_review"}
