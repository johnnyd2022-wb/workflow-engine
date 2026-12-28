"""Matching that stops half way, and stock a sale leaves for the next sync (WB SALE-LINES-LOCK-ONE-BY-ONE).

A Xero sync and "Re-run matching" save each invoice as they go. If one stops, what it matched stays matched, the
person is told, the sync lock is let go, and the next run does the rest: no sale is skipped and none takes its stock
twice. Stock a biz-e invoice couldn't move, because somebody else had the batch, is said too.
"""

# ruff: noqa: F811 -- re-exported pytest fixtures
import threading
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.core.db import SessionLocal, engine
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_tenant import XeroTenant
from app.features.crm.repositories.sales_traceability_repo import SalesTraceabilityConfigRepository
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from app.features.crm.services.xero_sync_service import XeroSyncService
from app.features.xero_sync.services.org_lock import _LOCK_NAMESPACE, org_lock_key
from app.features.xero_sync.services.runner import org_lock
from tests.product_outputs import link_product
from tests.sales_xero_helpers import remote_contact, remote_invoice, remote_line, sync
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_sale_batches_locked_first import _left, _xero_invoices, two  # noqa: F401
from tests.test_sales_bize_invoices import _draft, _line, db, shop, xero_calls  # noqa: F401
from tests.test_sales_overlaps import (  # noqa: F401
    CODE,
    _approve,
    _figures,
    _pairs,
    _stock,
    imported,
    sold,
    xero,
)
from tests.test_xero_void_return_concurrency import _in_thread

# Three days of 4 gin and 4 rum: the gin takes the 5 in the oldest batch, then the next; the rum has one batch of 20.
FIFO = [4, 1, 3, 4, 4, 4, 4]


def _matched(db, org_id):
    """What each invoice line took, from which batch."""
    db.expire_all()
    rows = db.query(SalesFifoAllocation).filter_by(org_id=org_id)
    return sorted((a.xero_invoice_id, a.xero_line_key, str(a.inventory_item_id), Decimal(a.quantity)) for a in rows)


def _stop_at(patch, invoice_id, after_stock_moved):
    match_lines = SalesTraceabilityService._match_lines

    def stops(self, org_id, invoice, **options):
        if invoice.xero_invoice_id != invoice_id:
            return match_lines(self, org_id, invoice, **options)
        if after_stock_moved:
            match_lines(self, org_id, invoice, **options)
        raise RuntimeError("the database went away")

    patch.setattr(SalesTraceabilityService, "_match_lines", stops)


@pytest.mark.parametrize("after_stock_moved", [False, True])
@pytest.mark.parametrize(
    ("stopped_at", "kept", "lines", "left"),
    [
        ("xi-0", "No new lines were matched", 0, [5, 20]),
        ("xi-1", "The 2 lines it matched are saved", 2, [1, 16]),
        ("xi-2", "The 4 lines it matched are saved", 4, [0, 12]),
    ],
)
def test_a_run_that_stops_says_what_it_kept_and_the_next_does_only_the_rest(
    db, two, monkeypatch, stopped_at, kept, lines, left, after_stock_moved
):
    org_id = two.shop.org_id
    _xero_invoices(db, two, 4, 4, 4)
    run = "/api/crm/matching/run"
    with monkeypatch.context() as patch:
        _stop_at(patch, stopped_at, after_stock_moved)
        stopped = two.shop.client.post(run)
    assert stopped.status_code == 500
    assert stopped.get_json() == {
        "error": f"Matching stopped before it finished. {kept}. Re-run matching to do the rest."
    }
    assert _left(db, two.lots) == left
    assert len({row[:2] for row in _matched(db, org_id)}) == lines
    with org_lock(engine, org_id) as taken:
        assert taken, "the sync lock is let go"

    assert two.shop.client.post(run).status_code == 200
    whole = _matched(db, org_id)
    assert sorted(row[3] for row in whole) == sorted(FIFO)
    assert [row[3] for row in whole if row[2] == str(two.shop.lots[0].id)] == [4, 1], "oldest sale, oldest batch"
    assert _left(db, two.lots) == [0, 8]
    assert two.shop.client.post(run).status_code == 200
    assert _matched(db, org_id) == whole and _left(db, two.lots) == [0, 8]


def test_two_runs_at_once_take_each_sales_stock_once(db, two, monkeypatch):
    """The sync lock keeps runs apart. If its connection dies, a second run can start while the first goes on."""
    org_id = two.shop.org_id
    _xero_invoices(db, two, 4, 4, 4)
    both = threading.Barrier(2, timeout=20)
    one_by_one = SalesTraceabilityService._match_one_by_one

    def together(self, *args):
        both.wait()  # neither has matched anything yet
        return one_by_one(self, *args)

    monkeypatch.setattr(SalesTraceabilityService, "_match_one_by_one", together)
    runs = [_in_thread(lambda s: SalesTraceabilityService(s).reconcile_org(org_id, commit=True)) for _ in range(2)]
    for thread, _outcome in runs:
        thread.join(30)
    assert [outcome.get("error") for _thread, outcome in runs] == [None, None]
    assert sorted(row[3] for row in _matched(db, org_id)) == sorted(FIFO)
    assert _left(db, two.lots) == [0, 8]


def _end_the_connection_holding_the_lock(org_id):
    """Only the one with this org's lock. Other tests and people use this database too."""
    params = {"ns": _LOCK_NAMESPACE, "key": org_lock_key(org_id) & 0xFFFFFFFF}
    with SessionLocal() as other:
        (pid,) = other.scalars(
            text(
                "SELECT l.pid FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
                "WHERE l.locktype = 'advisory' AND l.objsubid = 2 AND l.granted AND l.classid = :ns "
                "AND l.objid = CAST(:key AS oid) AND d.datname = current_database()"
            ),
            params,
        )
        assert other.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})


def test_the_sync_lock_ends_with_its_connection(shop):
    with org_lock(engine, uuid4()) as somebody_elses, pytest.raises(DBAPIError):  # letting go of it fails
        assert somebody_elses, "and letting go of this one works, after that"
        with org_lock(engine, shop.org_id) as taken:
            assert taken
            _end_the_connection_holding_the_lock(shop.org_id)
            with org_lock(engine, shop.org_id, wait_ms=5000) as again:
                assert again
    with org_lock(engine, shop.org_id) as taken:
        assert taken


def test_a_run_whose_lock_connection_dies_still_says_it_finished(db, two, monkeypatch):
    _xero_invoices(db, two, 4)
    match_lines = SalesTraceabilityService._match_lines

    def dies(self, *args, **options):
        _end_the_connection_holding_the_lock(two.shop.org_id)
        return match_lines(self, *args, **options)

    monkeypatch.setattr(SalesTraceabilityService, "_match_lines", dies)
    answer = two.shop.client.post("/api/crm/matching/run")
    assert (answer.status_code, answer.get_json()) == (200, {"summary": {"allocated": 2, "presold": 2}})
    assert _left(db, two.lots) == [1, 16]


def test_a_sync_that_stops_reports_what_it_matched(db, shop, xero, monkeypatch):
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    xero.invoices += [remote_invoice(remote, [remote_line(CODE, 2)], invoice_number=f"INV-{n}") for n in (7, 8)]
    xero.connect(db, shop.org_id)
    reached = []
    match_lines = SalesTraceabilityService._match_lines

    def stops(self, org_id, invoice, **options):
        reached.append(invoice)
        if len(reached) == 2:
            raise RuntimeError("the database went away")
        return match_lines(self, org_id, invoice, **options)

    with monkeypatch.context() as patch:
        patch.setattr(SalesTraceabilityService, "_match_lines", stops)
        result = XeroSyncService(db).full_sync(shop.org_id, triggered_by="test")
    assert (result.success, result.partial) == (False, True)
    assert (result.invoices_synced, result.sales_allocated) == (2, 1)
    said = db.query(EntityEvent).filter_by(org_id=shop.org_id, event_type="crm_xero.sync_failed").one().payload
    assert (said["status"], said["invoices_synced"], said["sales_allocated"]) == ("partial", 2, 1)
    assert _stock(db, shop) == 23
    sync(db, shop.org_id)
    assert _stock(db, shop) == 21


def test_a_sync_with_nothing_new_that_stops_reports_what_it_matched(db, shop, xero, monkeypatch):
    """Two Xero sales waited for stock. It has arrived, and Xero has sent nothing since."""
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    xero.invoices += [remote_invoice(remote, [remote_line(CODE, 2)], invoice_number=f"INV-{n}") for n in (7, 8)]
    xero.connect(db, shop.org_id)
    batches = [db.get(InventoryItem, lot.id) for lot in shop.lots]
    repo = InventoryRepository(db)
    held = [batch.quantity for batch in batches]
    for batch in batches:
        repo.set_inventory_item_quantity(batch.id, shop.org_id, "0")
    sync(db, shop.org_id)
    for batch, quantity in zip(batches, held, strict=True):
        repo.set_inventory_item_quantity(batch.id, shop.org_id, str(quantity))
    xero.contacts.clear()
    xero.invoices.clear()
    tenant = db.query(XeroTenant).filter_by(org_id=shop.org_id).one()
    resume = tenant.last_successful_sync_at
    db.query(EntityEvent).filter_by(org_id=shop.org_id, event_type="crm_xero.sync_failed").delete()
    db.commit()
    reached = []
    match_lines = SalesTraceabilityService._match_lines

    def stops(self, org_id, invoice, **options):
        reached.append(invoice)
        if len(reached) == 2:
            raise RuntimeError("the database went away")
        return match_lines(self, org_id, invoice, **options)

    with monkeypatch.context() as patch:
        patch.setattr(SalesTraceabilityService, "_match_lines", stops)
        result = XeroSyncService(db).incremental_sync(shop.org_id, triggered_by="test")
    assert (result.contacts_synced, result.invoices_synced, result.sales_allocated) == (0, 0, 1)
    assert (result.success, result.partial) == (False, True)
    assert "The 1 line it matched is saved" in result.errors[0]
    said = db.query(EntityEvent).filter_by(org_id=shop.org_id, event_type="crm_xero.sync_failed").one().payload
    assert (said["status"], said["sales_allocated"]) == ("partial", 1)
    db.expire_all()
    assert tenant.last_successful_sync_at == resume, "the next sync starts from the same place"
    assert _stock(db, shop) == 23


def test_a_sync_that_only_put_stock_back_before_it_stopped_says_so(db, shop, xero, monkeypatch):
    """Codex on !1071: batches are chosen by hand, and the product of two sales was changed to another one."""
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    xero.invoices += [remote_invoice(remote, [remote_line(CODE, 2)], invoice_number=f"INV-{n}") for n in (7, 8)]
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    assert _stock(db, shop) == 21
    xero.contacts.clear()
    xero.invoices.clear()
    SalesTraceabilityConfigRepository(db).upsert(shop.org_id, matching_strategy="manual")
    other = link_product(db, shop.org_id, "Rum")
    for mapping in db.query(ProductMapping).filter_by(org_id=shop.org_id):
        mapping.biz_e_source_output_id = other
    tenant = db.query(XeroTenant).filter_by(org_id=shop.org_id).one()
    resume = tenant.last_successful_sync_at
    db.query(EntityEvent).filter_by(org_id=shop.org_id, event_type="crm_xero.sync_failed").delete()
    db.commit()
    reached = []
    match_lines = SalesTraceabilityService._match_lines

    def stops(self, org_id, invoice, **options):
        reached.append(invoice)
        if len(reached) == 2:
            raise RuntimeError("the database went away")
        return match_lines(self, org_id, invoice, **options)

    with monkeypatch.context() as patch:
        patch.setattr(SalesTraceabilityService, "_match_lines", stops)
        result = XeroSyncService(db).incremental_sync(shop.org_id, triggered_by="test")
    assert _stock(db, shop) == 23, "the first sale's 2 went back"
    assert (result.success, result.partial) == (False, True)
    assert "No new lines were matched. Stock from 1 earlier match was put back" in result.errors[0]
    said = db.query(EntityEvent).filter_by(org_id=shop.org_id, event_type="crm_xero.sync_failed").one().payload
    assert said["status"] == "partial"
    db.expire_all()
    assert tenant.last_successful_sync_at == resume, "the next sync starts from the same place"


# --- a biz-e invoice whose Xero copy's batch is busy ----------------------------------------------


def _hold(session, lot_id):
    session.query(InventoryItem.id).filter_by(id=lot_id).with_for_update().one()


def test_voiding_says_when_the_xero_sale_still_has_to_take_its_stock(db, shop, imported):
    lot_id = shop.lots[1].id
    with Session(engine) as other:
        _hold(other, lot_id)
        answer = shop.client.post(f"/api/crm/invoices/{imported.bize['id']}/void")
    assert answer.status_code == 200, answer.get_json()
    assert answer.get_json()["matching"] == {"reversed": 1, "left_for_sync": 1}
    said = db.query(EntityEvent).filter_by(org_id=shop.org_id, event_type="crm_invoice.voided").one().payload
    assert said["matching"]["left_for_sync"] == 1
    assert _stock(db, shop) == 25
    (waiting,) = shop.client.get("/api/crm/matching").get_json()["unmatched"]
    assert (waiting["invoice_number"], waiting["reason"]) == ("INV-7", "awaiting_replay")
    sync(db, shop.org_id)
    assert _stock(db, shop) == 22
    assert shop.client.get("/api/crm/matching").get_json()["unmatched"] == []


def test_editing_says_when_a_held_xero_sale_still_has_its_stock(db, shop, xero):
    """The new reference makes it the Xero sale's copy, so that one is held. Its stock can't go back yet."""
    long_ago = sales_today() - timedelta(days=10)
    bize = _approve(shop, _draft(shop, [_line(shop, 3)], invoice_date=long_ago.isoformat())["id"])
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    copy = remote_invoice(remote, [remote_line(CODE, 3)], invoice_number="INV-7")
    copy.reference = "PO 9"
    xero.invoices.append(copy)
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    assert _pairs(shop)["items"] == [] and _stock(db, shop) == 19
    lot_id = shop.lots[0].id
    with Session(engine) as other:
        _hold(other, lot_id)
        answer = shop.client.patch(f"/api/crm/invoices/{bize['id']}", json={"reference": "PO 9"})
    assert answer.status_code == 200, answer.get_json()
    assert answer.get_json()["matching"] == {"left_for_sync": 1}
    held = _pairs(shop)["held"]
    assert (held["count"], held["stock_to_put_back"]) == (1, 1)
    assert _stock(db, shop) == 19
    sync(db, shop.org_id)
    assert _pairs(shop)["held"]["stock_to_put_back"] == 0
    assert _stock(db, shop) == 22


def _held_with_its_stock_out(db, shop, xero):
    """One sale of 3, in biz-e and in Xero. The Xero copy was just held, but its batch was busy, so both still have
    their stock: 19 of 25."""
    long_ago = sales_today() - timedelta(days=10)
    bize = _approve(shop, _draft(shop, [_line(shop, 3)], invoice_date=long_ago.isoformat())["id"])
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    copy = remote_invoice(remote, [remote_line(CODE, 3)], invoice_number="INV-7")
    copy.reference = "PO 9"
    xero.invoices.append(copy)
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    with Session(engine) as other:
        _hold(other, shop.lots[0].id)
        assert shop.client.patch(f"/api/crm/invoices/{bize['id']}", json={"reference": "PO 9"}).status_code == 200
    assert _stock(db, shop) == 19
    sale_line = db.query(SalesFifoAllocation).filter_by(org_id=shop.org_id, xero_invoice_id=copy.invoice_id).first()
    return bize, sale_line


def _return_one(shop, sale_line):
    body = {
        "allocation_id": str(sale_line.id),
        "condition": "resaleable",
        "quantity": "1",
        "received_on": sales_today().isoformat(),
    }
    return shop.client.post("/api/crm/returns", json=body, headers={"Idempotency-Key": str(uuid4())})


def test_goods_cannot_come_back_against_a_xero_copy_whose_stock_is_going_back(db, shop, xero):
    """Codex on !1071: a return from a page left open on the Xero invoice left stock one short."""
    bize, sale_line = _held_with_its_stock_out(db, shop, xero)
    refused = _return_one(shop, sale_line)
    assert refused.status_code == 409, refused.get_json()
    assert "record the return against the invoice that counts" in refused.get_json()["error"]
    assert _stock(db, shop) == 19
    sync(db, shop.org_id)
    assert _stock(db, shop) == 22
    (counted,) = db.query(SalesFifoAllocation).filter_by(org_id=shop.org_id)
    assert counted.xero_invoice_id == f"bize:{bize['id']}"
    assert _return_one(shop, counted).status_code == 201
    sync(db, shop.org_id)
    assert _stock(db, shop) == 23


def test_a_return_saved_just_before_the_copy_was_held_keeps_both_sales_counted(db, shop, xero, monkeypatch):
    """It read the sale before it was held and finished after. Its stock can't go back whole, so somebody decides."""
    _bize, sale_line = _held_with_its_stock_out(db, shop, xero)
    with monkeypatch.context() as patch:
        patch.setattr("app.features.crm.services.sales_returns._refuse_held_sale", lambda *_args: None, raising=False)
        assert _return_one(shop, sale_line).status_code == 201
    for _run in range(2):
        sync(db, shop.org_id)
        assert _stock(db, shop) == 20
        assert db.query(XeroInvoice).filter_by(org_id=shop.org_id, source="xero").one().overlap is None
        (pair,) = _pairs(shop)["items"]
        assert pair["stock_tied"] is True
