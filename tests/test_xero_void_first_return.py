"""wb XERO-VOID-FIRST-RETURN: a credit-note return that arrives after its invoice was voided in Xero
must not be recorded as new stock.

Voiding a sale puts everything it took back into the batch (wb XERO-VOID-AFTER-RETURN). A
credit-note return for that invoice recorded afterwards finds no sale line any more; it used to
fall through to "sale line not known" and create a lot of its own, so the same units were in
stock twice. Voided-then-returned is refused instead, naming why. A voided invoice whose sale
never took Biz-E stock (nothing was put back) still records the return as its own lot.
"""

from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.models.lot_hold import LotHold
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services import sales_returns
from tests import test_xero_void_after_return as void_after
from tests.test_crm_contact_sync import _connect

db = void_after.db
org = void_after.org
INVOICE_ID = void_after.INVOICE_ID
PRODUCT = void_after.PRODUCT


@pytest.fixture(autouse=True)
def cleanup(db, org):
    yield
    db.rollback()
    db.query(SalesReturn).filter(SalesReturn.org_id == org.id).delete(synchronize_session=False)
    db.query(LotHold).filter(LotHold.org_id == org.id).delete(synchronize_session=False)
    for model in (
        InventoryMovement,
        InventoryWastage,
        SalesFifoAllocation,
        EntityEvent,
        InventoryItem,
        XeroCreditNoteLine,
        XeroCreditNote,
        XeroInvoiceLineItem,
        XeroInvoice,
        ProductMapping,
    ):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def _credit_note(db, org_id, quantity="2"):
    """A Xero credit note for ``quantity`` of the gin, allocated to the sale's invoice."""
    tenant = db.query(XeroInvoice.xero_tenant_id).filter_by(org_id=org_id, xero_invoice_id=INVOICE_ID).scalar()
    mapping = db.query(ProductMapping).filter_by(org_id=org_id, biz_e_product_name=PRODUCT).one()
    note = XeroCreditNote(
        org_id=org_id,
        xero_credit_note_id=f"cn-{uuid4()}",
        xero_tenant_id=tenant or "tenant",
        number="CN-VOID",
        status="AUTHORISED",
        total=Decimal("20"),
        date=date(2026, 12, 2),
        allocated_invoice_ids=[INVOICE_ID],
    )
    db.add(note)
    db.flush()
    line = XeroCreditNoteLine(
        org_id=org_id,
        credit_note_id=note.id,
        line_key="cn-void-line",
        description="Dry gin",
        quantity=Decimal(quantity),
        line_amount=Decimal("20"),
        product_mapping_id=mapping.id,
    )
    db.add(line)
    db.commit()
    return line


def _record(db, org_id, line, condition="resaleable"):
    return sales_returns.record_return(
        db,
        org_id,
        None,
        condition=condition,
        quantity="2",
        received_on=date(2026, 12, 2),
        credit_note_line_id=line.id,
    )


def _lots(db, org_id):
    db.expire_all()
    return {i.id: Decimal(str(i.quantity)) for i in db.query(InventoryItem).filter(InventoryItem.org_id == org_id)}


@pytest.mark.parametrize("condition", ["resaleable", "damaged", "destroyed"])
def test_a_credit_note_return_after_a_void_never_adds_the_units_again(db, org, monkeypatch, condition):
    _connect(db, org.id)
    (lot_id,) = void_after._batches(db, org.id, 10)
    void_after._sync(db, org.id, monkeypatch, void_after._xero_sale("AUTHORISED", 6))
    assert void_after._qty(db, lot_id) == Decimal("4")

    # Voided first: the sync puts all 6 back into the batch. The credit note for 2 of them,
    # allocated to that invoice, is then waiting to have its goods recorded.
    void_after._sync(db, org.id, monkeypatch, void_after._xero_sale("VOIDED", 6))
    assert _lots(db, org.id) == {lot_id: Decimal("10")}
    line = _credit_note(db, org.id)

    with pytest.raises(sales_returns.ReturnConflictError, match="voided"):
        _record(db, org.id, line, condition)
    db.rollback()

    # Nothing moved: the batch holds the 10 made, and no lot of its own was created.
    assert _lots(db, org.id) == {lot_id: Decimal("10")}
    assert db.query(SalesReturn).filter(SalesReturn.org_id == org.id).count() == 0


def test_a_voided_sale_that_never_took_stock_still_records_its_return(db, org, monkeypatch):
    """No sale line was ever made (nothing was put back by the void): the goods are new stock."""
    _connect(db, org.id)
    (lot_id,) = void_after._batches(db, org.id, 10)
    void_after._sync(db, org.id, monkeypatch, void_after._xero_sale("VOIDED", 6))
    assert void_after._qty(db, lot_id) == Decimal("10")
    line = _credit_note(db, org.id)

    ret = _record(db, org.id, line)
    db.commit()
    assert ret.resulting_lot_id != lot_id
    assert _lots(db, org.id) == {lot_id: Decimal("10"), ret.resulting_lot_id: Decimal("2")}


def test_a_fully_returned_sale_voided_later_refuses_another_return(db, org, monkeypatch):
    """Codex on !872: all 6 came back before the void, so the void put nothing back (no reversal).
    The sale still took Biz-E stock, so a later credit-note return would add 2 that never left."""
    _connect(db, org.id)
    (lot_id,) = void_after._batches(db, org.id, 10)
    void_after._sync(db, org.id, monkeypatch, void_after._xero_sale("AUTHORISED", 6))
    allocation = void_after._allocations(db, org.id)[lot_id]
    void_after._return(db, org.id, allocation.id, "resaleable", "6")
    void_after._sync(db, org.id, monkeypatch, void_after._xero_sale("VOIDED", 6))
    assert _lots(db, org.id) == {lot_id: Decimal("10")}
    line = _credit_note(db, org.id)

    with pytest.raises(sales_returns.ReturnConflictError, match="voided"):
        _record(db, org.id, line)
    db.rollback()
    assert _lots(db, org.id) == {lot_id: Decimal("10")}
    assert db.query(SalesReturn).filter(SalesReturn.org_id == org.id).count() == 1
