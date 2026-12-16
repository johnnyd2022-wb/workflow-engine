"""wb XERO-EDIT-AFTER-RETURN, two connections: a return recorded while a Xero sync applies an edit.

No new lock: the sync already takes the sale lines it will change before any batch (wb
XERO-VOID-AFTER-RETURN), and counts returns only after. This pins that an edit keeps to it: a
return still open when the edit runs is waited for and counted, so its units are neither put
back a second time nor left off the sale line they came from.
"""

import threading
from datetime import date
from decimal import Decimal

from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services import sales_returns
from app.features.crm.services.sales_traceability_service import SaleLinesChangedError, SalesTraceabilityService
from app.features.crm.services.xero_sync_service import XeroSyncService
from tests import test_crm as crm_fixtures
from tests.test_crm_contact_sync import _connect
from tests.test_xero_void_after_return import _batches, _qty, _sync
from tests.test_xero_void_return_concurrency import (
    WAIT,
    _fake_xero,
    _in_thread,
    _sale,
    _until_blocked_or_done,
    cleanup,  # noqa: F401  (autouse)
)

db = crm_fixtures.db
org = crm_fixtures.org


def test_a_return_open_while_a_sync_edits_the_line_is_counted_once(db, org, monkeypatch):
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _sale("xi-race-edit", "AUTHORISED", 6))
    (allocation,) = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).all()

    # The return is recorded on this connection and left open (it holds the sale line)...
    sales_returns.record_return(
        db,
        org.id,
        None,
        condition="resaleable",
        quantity="2",
        received_on=date(2026, 12, 2),
        allocation_id=allocation.id,
    )

    # ...while the sync applies an edit to 7 on another.
    _fake_xero(monkeypatch, [_sale("xi-race-edit", "AUTHORISED", 7)])
    sync, outcome = _in_thread(lambda s: XeroSyncService(s).full_sync(org.id, triggered_by="test"))
    _until_blocked_or_done(sync)
    assert sync.is_alive(), "the edit must wait for the open return, not run past it"
    db.commit()
    sync.join(WAIT)
    assert not sync.is_alive()
    assert "error" not in outcome, outcome
    assert not outcome["value"].errors, outcome["value"].errors

    # 10 - 6 sold + 2 back = 6; the edit puts back the 4 kept and takes 7 - 2 = 5.
    assert _qty(db, lot_id) == Decimal("5")
    lines = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).all()
    assert sum((Decimal(str(a.quantity)) for a in lines), Decimal("0")) == Decimal("7")
    left = sum(
        (Decimal(str(a.quantity)) - sales_returns._returned_on_allocation(db, org.id, a.id) for a in lines),
        Decimal("0"),
    )
    assert left == Decimal("5")


def test_a_return_waiting_behind_an_edit_reads_the_edited_sale_line(db, org, monkeypatch):
    """Codex on !853: 10 made, 6 sold, 2 back. A return on another connection has already loaded the
    sale line (6 sold) when an edit down to 3 takes it. The edit keeps the line's id, so once the
    edit commits the return gets the lock on the same row: it must count from the 3 now sold (1
    left to return), not the 6 it read before, or it takes back 2 and the batch reaches 11."""
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _sale("xi-race-edit-down", "AUTHORISED", 6))
    (allocation,) = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).all()
    sales_returns.record_return(
        db,
        org.id,
        None,
        condition="resaleable",
        quantity="2",
        received_on=date(2026, 12, 2),
        allocation_id=allocation.id,
    )
    db.commit()
    assert _qty(db, lot_id) == Decimal("6")

    loaded, go = threading.Event(), threading.Event()

    def return_two_more(session):
        # Held, as a caller that looked at the sale line first would (the identity map is weak).
        seen = session.get(SalesFifoAllocation, allocation.id)
        assert Decimal(str(seen.quantity)) == Decimal("6")
        loaded.set()
        go.wait(WAIT)
        return sales_returns.record_return(
            session,
            org.id,
            None,
            condition="resaleable",
            quantity="2",
            received_on=date(2026, 12, 3),
            allocation_id=seen.id,
        )

    returning, outcome = _in_thread(return_two_more)
    assert loaded.wait(WAIT)

    # The edit to 3, held open on this connection: it keeps the 2 returned, puts back 4, takes 1.
    db.query(XeroInvoiceLineItem).filter(XeroInvoiceLineItem.org_id == org.id).update({"quantity": Decimal("3")})
    SalesTraceabilityService(db).reconcile_org(org.id)
    go.set()
    _until_blocked_or_done(returning)
    assert returning.is_alive(), "the return must wait for the edit holding its sale line"
    db.commit()
    returning.join(WAIT)
    assert not returning.is_alive()

    assert isinstance(outcome.get("error"), sales_returns.ReturnError), outcome
    assert "Only 1 more" in str(outcome["error"])
    assert _qty(db, lot_id) == Decimal("9")


def test_an_assignment_waiting_behind_a_xero_edit_refuses_the_quantity_it_read_before(db, org, monkeypatch):
    """Codex on !853: manual matching, 6 sold and 2 back, held at an edit to 7, so Choose batch asks for
    5. A further edit to 3 is applied on one connection while the assignment for 5 waits on the
    other. Once the edit commits the assignment must not go on with the 7 it read before the lock
    (leaving 7 sold on a line of 3): it refuses as retryable and moves nothing."""
    from tests.test_xero_edit_after_return import _matching

    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _sale("xi-race-assign", "AUTHORISED", 6))
    (allocation,) = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).all()
    sales_returns.record_return(
        db,
        org.id,
        None,
        condition="resaleable",
        quantity="2",
        received_on=date(2026, 12, 2),
        allocation_id=allocation.id,
    )
    db.commit()

    with _matching(db, org.id, matching_strategy="manual"):
        _sync(db, org.id, monkeypatch, _sale("xi-race-assign", "AUTHORISED", 7))
        assert _qty(db, lot_id) == Decimal("6")

        # The edit to 3, held open on this connection (it holds the line's sale lines)...
        db.query(XeroInvoiceLineItem).filter(XeroInvoiceLineItem.org_id == org.id).update({"quantity": Decimal("3")})
        SalesTraceabilityService(db).reconcile_org(org.id)

        # ...while the owner's pick of 5, made against the 7, waits on the other.
        assigning, outcome = _in_thread(
            lambda s: SalesTraceabilityService(s).assign_line(
                org.id,
                "xi-race-assign",
                "xi-race-assign-line",
                [{"inventory_item_id": str(lot_id), "quantity": "5"}],
            )
        )
        _until_blocked_or_done(assigning)
        assert assigning.is_alive(), "the assignment must wait for the edit holding the sale line"
        db.commit()
        assigning.join(WAIT)
        assert not assigning.is_alive()

        assert isinstance(outcome.get("error"), SaleLinesChangedError), outcome
        db.expire_all()
        lines = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).all()
        assert sum((Decimal(str(a.quantity)) for a in lines), Decimal("0")) == Decimal("6")
        assert _qty(db, lot_id) == Decimal("6")
