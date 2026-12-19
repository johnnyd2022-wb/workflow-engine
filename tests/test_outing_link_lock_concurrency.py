"""wb XERO-VOID-AFTER-RETURN, two connections: an outing links a Xero line while it is reassigned.

Closing an outing with a linked invoice line undoes that line's warehouse match. It must hold the
sale lines it undoes before it touches their batch (sale lines by id, then batches, as every other
writer does). Locking the ids it read is not enough on its own: when the line is reassigned while
the outing waits, the old sale line is gone by the time the lock returns, and the replacement was
never locked. The outing must see that and lock the replacement before any stock moves.
"""

import threading
from datetime import date
from decimal import Decimal

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.domain.inventory_quantity_guard import InventoryQuantityWriteReason, allow_inventory_quantity_write
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.services import sales_returns
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from app.features.tastings.models import TastingAllocation
from app.features.tastings.services import tasting_service as service
from tests.test_stock_outings import _event, _map, _sale
from tests.test_tastings import world  # noqa: F401 -- shared fixture
from tests.test_xero_void_return_concurrency import WAIT, _in_thread, _until_blocked_or_done


def _line_ids(db, org_id, invoice_id):
    db.expire_all()
    return [
        a_id
        for (a_id,) in db.query(SalesFifoAllocation.id).filter(
            SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.xero_invoice_id == invoice_id
        )
    ]


def test_an_outing_linking_a_line_reassigned_while_it_waits_locks_the_replacement(db, world, monkeypatch):  # noqa: F811
    """Codex's repro on !851 (8d121721). A batch reassignment of an invoice line is left open. An
    outing closing with that line linked reads the old sale line and waits to lock it. The
    reassignment commits: the old row is gone, so the lock returns without the replacement. The
    outing then undid the replacement unlocked, holding the batch; a resaleable return against the
    replacement locked it and waited for the batch, and the outing's delete waited on the return:
    Postgres aborted one. Now the outing locks the replacement first, so the return waits on the
    sale line and, after the outing commits, finds it gone."""
    org, rep, item, *_ = world
    with allow_inventory_quantity_write(InventoryQuantityWriteReason.MANUAL_API_UPDATE):
        item.quantity = Decimal("15")
        db.commit()
    event = _event(db, world)  # ten go out to the event; five stay behind
    _map(db, org, item)
    invoice = _sale(db, org, "3")
    SalesTraceabilityService(db).reconcile_org(org.id)  # matched to the warehouse
    db.commit()
    db.refresh(item)
    assert item.quantity == 2
    (old_id,) = _line_ids(db, org.id, invoice.xero_invoice_id)
    (outing_line,) = db.query(TastingAllocation).filter(TastingAllocation.tasting_id == event.id).all()
    db.commit()

    reassigned_open = threading.Event()
    commit_reassignment = threading.Event()
    outing_holds_batch = threading.Event()
    go_on = threading.Event()
    marker = threading.local()
    reverse = InventoryRepository.reverse_final_product_fifo_consumption

    def pausing(self, *args, **kw):
        moved = reverse(self, *args, **kw)
        if getattr(marker, "outing", False) and not outing_holds_batch.is_set():
            outing_holds_batch.set()  # the outing now holds the batch row
            go_on.wait(WAIT)
        return moved

    monkeypatch.setattr(InventoryRepository, "reverse_final_product_fifo_consumption", pausing)

    def reassign(session):
        SalesTraceabilityService(session).assign_line(
            org.id, invoice.xero_invoice_id, "INV-EVENT-1", [{"inventory_item_id": str(item.id), "quantity": "3"}]
        )
        reassigned_open.set()
        commit_reassignment.wait(WAIT)

    def close_outing(session):
        marker.outing = True
        service.finalise(
            session,
            org.id,
            rep.id,
            event.id,
            {
                "usage": [{"allocation_id": str(outing_line.id), "used_volume_ml": "0", "sold_units": "7"}],
                "invoice_lines": [
                    {
                        "allocation_id": str(outing_line.id),
                        "xero_invoice_id": invoice.xero_invoice_id,
                        "line_key": "INV-EVENT-1",
                    }
                ],
            },
        )

    reassigning, reassigned = _in_thread(reassign)
    assert reassigned_open.wait(WAIT)
    closing, closed = _in_thread(close_outing)
    _until_blocked_or_done(closing)  # waiting to lock the old sale line
    commit_reassignment.set()
    reassigning.join(WAIT)
    assert not reassigning.is_alive() and "error" not in reassigned, reassigned
    (new_id,) = _line_ids(db, org.id, invoice.xero_invoice_id)
    assert new_id != old_id
    assert outing_holds_batch.wait(WAIT)

    returning, returned = _in_thread(
        lambda s: sales_returns.record_return(
            s,
            org.id,
            None,
            condition="resaleable",
            quantity="1",
            received_on=date(2026, 10, 21),
            allocation_id=new_id,
        )
    )
    _until_blocked_or_done(returning)
    go_on.set()
    closing.join(WAIT)
    returning.join(WAIT)
    assert not closing.is_alive() and not returning.is_alive()

    assert "error" not in closed, closed
    # The return waited for the outing, then found the warehouse sale line gone: refused, no deadlock.
    assert isinstance(returned.get("error"), LookupError), returned
    db.expire_all()
    assert db.get(InventoryItem, item.id).quantity == 5  # the three invoiced never left the warehouse
    linked = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.xero_invoice_id == invoice.xero_invoice_id).all()
    assert [(a.quantity, a.tasting_allocation_id) for a in linked] == [(3, outing_line.id)]
