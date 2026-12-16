"""wb XERO-EDIT-AFTER-RETURN, two connections: a return recorded while a Xero sync applies an edit.

No new lock: the sync already takes the sale lines it will change before any batch (wb
XERO-VOID-AFTER-RETURN), and counts returns only after. This pins that an edit keeps to it: a
return still open when the edit runs is waited for and counted, so its units are neither put
back a second time nor left off the sale line they came from.
"""

from datetime import date
from decimal import Decimal

from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.services import sales_returns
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
