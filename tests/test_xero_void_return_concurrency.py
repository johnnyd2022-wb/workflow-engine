"""wb XERO-VOID-AFTER-RETURN, two connections: a return recorded while a Xero sync voids the sale.

Every path that touches sale lines and batches takes its locks in one order: the credited line,
then sale lines by id, then batches. A sync takes the sale lines it will undo before it moves any
stock, so a return either finishes first (and the void nets it off) or waits and finds the sale
line gone. A batch reassignment takes its line's sale lines first too. Each test here goes red
without that order: the first counts returned units twice, the second and third deadlock. The
last guards the other side: sale lines a sync leaves alone are not locked at all.
"""

import threading
import time
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError

from app.core.db import SessionLocal, engine
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.models.lot_hold import LotHold
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services import sales_returns
from app.features.crm.services import xero_api_client as xero_api_client_module
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from app.features.crm.services.xero_sync_service import XeroSyncService
from tests import test_crm as crm_fixtures
from tests.test_crm_contact_sync import _connect
from tests.test_xero_void_after_return import _batches, _qty, _sync, _xero_sale

db = crm_fixtures.db
org = crm_fixtures.org

WAIT = 15  # seconds; a lock wait shows within milliseconds, this only bounds a hung test


@pytest.fixture(autouse=True)
def cleanup(db, org):
    yield
    db.rollback()
    db.query(SalesReturn).filter(SalesReturn.org_id == org.id).delete(synchronize_session=False)
    db.query(LotHold).filter(LotHold.org_id == org.id).delete(synchronize_session=False)
    for model in (
        XeroCreditNoteLine,
        XeroCreditNote,
        InventoryMovement,
        InventoryWastage,
        SalesFifoAllocation,
        EntityEvent,
        InventoryItem,
        XeroInvoiceLineItem,
        XeroInvoice,
        ProductMapping,
    ):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def _sale(invoice_id: str, status: str, quantity: int):
    invoice = _xero_sale(status, quantity)
    invoice.invoice_id = invoice_id
    invoice.invoice_number = invoice_id.upper()
    invoice.line_items[0].line_item_id = f"{invoice_id}-line"
    return invoice


def _fake_xero(monkeypatch, invoices):
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "get_all_contacts", lambda self, **kw: [])
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "get_all_invoices", lambda self, **kw: list(invoices))
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "fetch_all_credit_notes", lambda self, **kw: [])
    # The test's credit note has no tax on its line; never ask the real Xero for it.
    monkeypatch.setattr(XeroSyncService, "_backfill_credit_note_line_tax", lambda self, *a, **kw: None)


def _in_thread(fn):
    """Run ``fn(session)`` on its own connection; the outcome lands in the returned dict."""
    outcome: dict = {}

    def run():
        session = SessionLocal()
        try:
            outcome["value"] = fn(session)
            session.commit()
        except Exception as exc:  # noqa: BLE001 - the test asserts on it
            session.rollback()
            outcome["error"] = exc
        finally:
            session.close()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def _waiting_on_a_lock() -> int:
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
        ).scalar()


def _until_blocked_or_done(thread) -> None:
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        if not thread.is_alive() or _waiting_on_a_lock():
            return
        time.sleep(0.05)
    raise AssertionError("the other connection neither finished nor waited on a lock")


def test_a_credit_note_return_open_while_a_void_syncs_is_counted_once(db, org, monkeypatch):
    """Codex's repro on !851: a damaged credit-note return of 2 against a 6-unit sale from a
    10-unit batch, still uncommitted when a full sync voids the sale. The void must wait for it
    and put back only 4: the batch ends at 8 with 2 on hold, not 10 plus 2."""
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _sale("xi-race-cn", "AUTHORISED", 6))
    assert _qty(db, lot_id) == Decimal("4")
    mapping = db.query(ProductMapping).filter(ProductMapping.org_id == org.id).one()
    note = XeroCreditNote(
        org_id=org.id,
        xero_credit_note_id=f"cn-{uuid4()}",
        # The sale's own Xero connection: a credit from another can't return its goods.
        xero_tenant_id=db.query(XeroInvoice.xero_tenant_id)
        .filter(XeroInvoice.org_id == org.id, XeroInvoice.xero_invoice_id == "xi-race-cn")
        .scalar(),
        number="CN-RACE",
        status="AUTHORISED",
        total=Decimal("20"),
        date=date(2026, 12, 2),
        allocated_invoice_ids=["xi-race-cn"],
    )
    db.add(note)
    db.flush()
    line = XeroCreditNoteLine(
        org_id=org.id,
        credit_note_id=note.id,
        line_key="cn-race-line",
        description="Dry gin",
        quantity=Decimal("2"),
        line_amount=Decimal("20"),
        product_mapping_id=mapping.id,
    )
    db.add(line)
    db.commit()

    # The return is recorded on this connection and left open...
    ret = sales_returns.record_return(
        db,
        org.id,
        None,
        condition="damaged",
        quantity="2",
        received_on=date(2026, 12, 2),
        credit_note_line_id=line.id,
    )
    assert ret.allocation_id is not None
    held_lot = ret.resulting_lot_id

    # ...while the sync voids the sale on another.
    _fake_xero(monkeypatch, [_sale("xi-race-cn", "VOIDED", 6)])
    sync, outcome = _in_thread(lambda s: XeroSyncService(s).full_sync(org.id, triggered_by="test"))
    _until_blocked_or_done(sync)
    db.commit()
    sync.join(WAIT)
    assert not sync.is_alive()
    assert "error" not in outcome, outcome
    assert not outcome["value"].errors, outcome["value"].errors

    assert _qty(db, lot_id) == Decimal("8")
    assert _qty(db, held_lot) == Decimal("2")
    assert db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).count() == 0


def test_a_return_on_one_invoice_cannot_deadlock_a_sync_voiding_two_invoices_from_its_batch(db, org, monkeypatch):
    """Codex's repro (also on !851's base): two invoices sold from one batch, both voided in one
    sync. The sync reverses the first (holding the batch row); a resaleable return against the
    second then starts. Locking per invoice, the return holds the second sale line and waits for
    the batch while the sync holds the batch and waits for that sale line: Postgres aborts one.
    With the sync's sale lines locked up front, the return waits on the sale line instead, and
    after the void finds it gone."""
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _fake_xero(monkeypatch, [_sale("xi-race-a", "AUTHORISED", 3), _sale("xi-race-b", "AUTHORISED", 3)])
    result = XeroSyncService(db).full_sync(org.id, triggered_by="test")
    assert not result.errors, result.errors
    assert _qty(db, lot_id) == Decimal("4")
    lines = {
        a.xero_invoice_id: a.id for a in db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id)
    }
    assert set(lines) == {"xi-race-a", "xi-race-b"}
    db.commit()

    # Pause the sync right after it reverses its first invoice: the batch row is now held.
    first_reversed = threading.Event()
    go_on = threading.Event()
    seen: list[str] = []
    reverse = SalesTraceabilityService._reverse_invoice_allocations

    def pausing(self, org_id, invoice_id, **kw):
        restored = reverse(self, org_id, invoice_id, **kw)
        if not seen:
            seen.append(invoice_id)
            first_reversed.set()
            go_on.wait(WAIT)
        return restored

    monkeypatch.setattr(SalesTraceabilityService, "_reverse_invoice_allocations", pausing)
    _fake_xero(monkeypatch, [_sale("xi-race-a", "VOIDED", 3), _sale("xi-race-b", "VOIDED", 3)])
    sync, synced = _in_thread(lambda s: XeroSyncService(s).full_sync(org.id, triggered_by="test"))
    assert first_reversed.wait(WAIT)
    other = ({"xi-race-a", "xi-race-b"} - set(seen)).pop()

    returning, returned = _in_thread(
        lambda s: sales_returns.record_return(
            s,
            org.id,
            None,
            condition="resaleable",
            quantity="1",
            received_on=date(2026, 12, 2),
            allocation_id=lines[other],
        )
    )
    _until_blocked_or_done(returning)
    go_on.set()
    sync.join(WAIT)
    returning.join(WAIT)
    assert not sync.is_alive() and not returning.is_alive()

    assert "error" not in synced, synced
    assert not synced["value"].errors, synced["value"].errors
    # The return waited for the void, then found the sale gone: refused, not a deadlock.
    assert isinstance(returned.get("error"), LookupError), returned
    assert _qty(db, lot_id) == Decimal("10")
    assert db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).count() == 0
    assert db.query(SalesReturn).filter(SalesReturn.org_id == org.id).count() == 0


@pytest.mark.parametrize("voided", [("xi-move-b",), ("xi-move-a", "xi-move-b")], ids=["other-sale", "both-sales"])
def test_reassigning_a_sale_to_its_batch_cannot_deadlock_a_sync_voiding_sales_from_it(db, org, monkeypatch, voided):
    """Codex's repro on !851 (1f209547): two approved invoices sold from one batch. The owner
    reassigns A's batch and is paused once its reversal holds the batch row, before A's sale line
    is deleted. An incremental sync then voids B. Locking every sale line of the org up front, the
    sync held A's line and waited for the batch while the reassignment waited on A's line:
    Postgres aborted one. Now the reassignment holds A's line before the batch, and the sync locks
    only B's. When the sync voids A as well, it waits on A's line; the reassignment commits a new
    sale line the sync never locked, so that void is left for the next sync rather than locked
    after a batch."""
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _fake_xero(monkeypatch, [_sale("xi-move-a", "AUTHORISED", 3), _sale("xi-move-b", "AUTHORISED", 3)])
    result = XeroSyncService(db).full_sync(org.id, triggered_by="test")
    assert not result.errors, result.errors
    assert _qty(db, lot_id) == Decimal("4")
    db.commit()

    paused = threading.Event()
    go_on = threading.Event()
    marker = threading.local()
    reverse = InventoryRepository.reverse_final_product_fifo_consumption

    def pausing(self, *args, **kw):
        moved = reverse(self, *args, **kw)
        if getattr(marker, "reassigning", False) and not paused.is_set():
            paused.set()  # the batch row is now held by the reassignment
            go_on.wait(WAIT)
        return moved

    monkeypatch.setattr(InventoryRepository, "reverse_final_product_fifo_consumption", pausing)

    def reassign(session):
        marker.reassigning = True
        return SalesTraceabilityService(session).assign_line(
            org.id, "xi-move-a", "xi-move-a-line", [{"inventory_item_id": str(lot_id), "quantity": "3"}]
        )

    reassigning, reassigned = _in_thread(reassign)
    assert paused.wait(WAIT)

    _fake_xero(monkeypatch, [_sale(invoice_id, "VOIDED", 3) for invoice_id in voided])
    sync, synced = _in_thread(lambda s: XeroSyncService(s).incremental_sync(org.id, triggered_by="test"))
    _until_blocked_or_done(sync)
    go_on.set()
    reassigning.join(WAIT)
    sync.join(WAIT)
    assert not reassigning.is_alive() and not sync.is_alive()

    assert "error" not in reassigned, reassigned
    assert "error" not in synced, synced
    assert not synced["value"].errors, synced["value"].errors
    assert _qty(db, lot_id) == Decimal("7")  # A still holds 3; B's 3 came back
    left = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).all()
    assert [(a.xero_invoice_id, a.quantity) for a in left] == [("xi-move-a", 3)]
    if "xi-move-a" in voided:
        # The next sync voids A's new sale line too: every unit is back.
        SalesTraceabilityService(db).reconcile_org(org.id)
        db.commit()
        assert _qty(db, lot_id) == Decimal("10")
        assert db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).count() == 0


def test_a_sync_locks_only_the_sale_lines_it_changes(db, org, monkeypatch):
    """Review on !851: an hourly sync reconciles the whole invoice history, and locking every sale
    line held up unrelated returns for seconds on a large org. While a sync that voids one invoice
    is still open, the other invoices' sale lines can be locked by anyone; the voided one can't."""
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 30)
    kept = [f"xi-kept-{n}" for n in range(20)]
    _fake_xero(monkeypatch, [_sale(i, "AUTHORISED", 1) for i in [*kept, "xi-gone"]])
    result = XeroSyncService(db).full_sync(org.id, triggered_by="test")
    assert not result.errors, result.errors
    assert _qty(db, lot_id) == Decimal("9")
    gone = (
        db.query(SalesFifoAllocation.id)
        .filter(SalesFifoAllocation.org_id == org.id, SalesFifoAllocation.xero_invoice_id == "xi-gone")
        .scalar()
    )
    db.commit()

    db.query(XeroInvoice).filter(
        XeroInvoice.org_id == org.id, XeroInvoice.xero_invoice_id == "xi-gone"
    ).one().status = "VOIDED"
    db.flush()
    summary = SalesTraceabilityService(db).reconcile_org(org.id)  # left open: its locks are held
    assert summary.get("reversed") == 1
    assert "deferred" not in summary

    table = SalesFifoAllocation.__table__
    others = select(table.c.id).where(table.c.org_id == org.id, table.c.xero_invoice_id != "xi-gone")
    voided = select(table.c.id).where(table.c.id == gone)

    def lock_now(statement) -> int:
        with engine.connect() as conn:
            try:
                return len(conn.execute(statement.with_for_update(nowait=True)).all())
            finally:
                conn.rollback()

    assert lock_now(others) == len(kept)
    with pytest.raises(OperationalError, match="could not obtain lock"):
        lock_now(voided)
    db.rollback()


def test_two_reassignments_of_one_line_at_once_leave_it_on_one_set_of_batches(db, org, monkeypatch):
    """Review on !851 (8d121721): a writer locked a line's sale lines with ``FOR UPDATE`` on a
    filter, which skips rows deleted while it waited and never sees their replacements. A second
    reassignment of the same line then found nothing to undo, took the stock again and failed on
    the sale line's unique key (an unhandled error, not "try again"). Its replacements are now
    locked too, so it undoes the first one's and the line ends on one set of batches."""
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _fake_xero(monkeypatch, [_sale("xi-twice", "AUTHORISED", 3)])
    result = XeroSyncService(db).full_sync(org.id, triggered_by="test")
    assert not result.errors, result.errors
    assert _qty(db, lot_id) == Decimal("7")
    db.commit()

    first_open = threading.Event()
    commit_first = threading.Event()
    picks = [{"inventory_item_id": str(lot_id), "quantity": "3"}]

    def first(session):
        SalesTraceabilityService(session).assign_line(org.id, "xi-twice", "xi-twice-line", picks)
        first_open.set()
        commit_first.wait(WAIT)

    one, first_done = _in_thread(first)
    assert first_open.wait(WAIT)
    two, second_done = _in_thread(
        lambda s: SalesTraceabilityService(s).assign_line(org.id, "xi-twice", "xi-twice-line", picks)
    )
    _until_blocked_or_done(two)  # waiting on the sale line the first holds
    commit_first.set()
    one.join(WAIT)
    two.join(WAIT)
    assert not one.is_alive() and not two.is_alive()

    assert "error" not in first_done, first_done
    assert "error" not in second_done, second_done
    db.expire_all()
    left = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).all()
    assert [(a.xero_invoice_id, a.quantity) for a in left] == [("xi-twice", 3)]
    assert _qty(db, lot_id) == Decimal("7")


def test_assigning_a_line_first_allocated_while_it_locks_refuses_rather_than_deadlock(db, org, monkeypatch):
    """Codex's repro on !851 (6d8fa8cd): the line starts with no sale lines. Assignment B locks
    the empty set, then assignment A commits the line's first sale line. B's final read picked
    up A's row, which B never locked, and reversed it, taking the batch first. A resaleable return
    against A's row locked it and waited for the batch; B's delete waited for the return:
    PostgreSQL aborted one (40P01). B now sees a row it doesn't hold and refuses (retryable, no
    stock touched), so the return goes through."""
    from app.features.crm.services.sales_traceability_service import SaleLinesChangedError

    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _fake_xero(monkeypatch, [_sale("xi-first", "AUTHORISED", 3)])
    result = XeroSyncService(db).full_sync(org.id, triggered_by="test")
    assert not result.errors, result.errors
    service = SalesTraceabilityService(db)
    service._reverse_allocations(service._line_allocations(org.id, "xi-first", "xi-first-line", lock=True))
    db.commit()
    assert _qty(db, lot_id) == Decimal("10")
    assert db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).count() == 0

    marker = threading.local()
    b_locked, go_b = threading.Event(), threading.Event()
    b_holds_batch, b_delete = threading.Event(), threading.Event()
    lock_lines = SalesTraceabilityService.lock_invoice_lines
    reverse = InventoryRepository.reverse_final_product_fifo_consumption

    def pausing_lock(self, *args, **kw):
        held = lock_lines(self, *args, **kw)
        if getattr(marker, "b", False) and not b_locked.is_set():
            assert held == set()  # nothing to lock yet
            b_locked.set()
            go_b.wait(WAIT)
        return held

    def pausing_reverse(self, *args, **kw):
        moved = reverse(self, *args, **kw)
        if getattr(marker, "b", False):
            b_holds_batch.set()  # the batch row is now held by B
            b_delete.wait(WAIT)
        return moved

    monkeypatch.setattr(SalesTraceabilityService, "lock_invoice_lines", pausing_lock)
    monkeypatch.setattr(InventoryRepository, "reverse_final_product_fifo_consumption", pausing_reverse)
    picks = [{"inventory_item_id": str(lot_id), "quantity": "3"}]

    def assign_b(session):
        marker.b = True
        return SalesTraceabilityService(session).assign_line(org.id, "xi-first", "xi-first-line", picks)

    b, b_done = _in_thread(assign_b)
    assert b_locked.wait(WAIT)
    a, a_done = _in_thread(
        lambda s: SalesTraceabilityService(s).assign_line(org.id, "xi-first", "xi-first-line", picks)
    )
    a.join(WAIT)
    assert not a.is_alive() and "error" not in a_done, a_done
    db.expire_all()
    (a_row,) = db.query(SalesFifoAllocation.id).filter(SalesFifoAllocation.org_id == org.id).all()
    db.commit()

    go_b.set()
    deadline = time.monotonic() + WAIT
    while b.is_alive() and not b_holds_batch.is_set() and time.monotonic() < deadline:
        time.sleep(0.02)
    returning, returned = _in_thread(
        lambda s: sales_returns.record_return(
            s,
            org.id,
            None,
            condition="resaleable",
            quantity="1",
            received_on=date(2026, 10, 21),
            allocation_id=a_row[0],
        )
    )
    _until_blocked_or_done(returning)
    b_delete.set()
    b.join(WAIT)
    returning.join(WAIT)
    assert not b.is_alive() and not returning.is_alive()

    assert not b_holds_batch.is_set(), ("B moved stock on a sale line it never locked", b_done, returned)
    assert isinstance(b_done.get("error"), SaleLinesChangedError), b_done
    assert "error" not in returned, returned
    db.expire_all()
    assert _qty(db, lot_id) == Decimal("8")  # A took 3, one came back resaleable
    left = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).all()
    assert [a.id for a in left] == [a_row[0]]
