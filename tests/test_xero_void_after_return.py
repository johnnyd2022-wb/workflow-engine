"""wb XERO-VOID-AFTER-RETURN: a Xero sale voided after a customer return puts back only what the
customer still had.

A customer return already moved its units (back into the batch, into a held lot, or onto the
wastage register). When the invoice is later voided in Xero, the sync reverses the sale: it must
put back only the units that never came back, or the returned ones are restored twice.
"""

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.models.lot_hold import LotHold
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services import sales_returns
from app.features.crm.services import xero_api_client as xero_api_client_module
from app.features.crm.services.xero_sync_service import XeroSyncService
from tests import test_crm as crm_fixtures
from tests.product_outputs import link_product
from tests.test_crm_contact_sync import _connect

db = crm_fixtures.db
org = crm_fixtures.org

PRODUCT = "Dry gin 700ml - final product"
INVOICE_ID = "xi-void-after-return"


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
        XeroInvoiceLineItem,
        XeroInvoice,
        ProductMapping,
    ):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


def _xero_sale(status: str, quantity: int):
    """One Xero ACCREC invoice, as the Xero SDK hands it to the sync."""
    return SimpleNamespace(
        invoice_id=INVOICE_ID,
        contact=None,
        invoice_number="INV-900",
        reference=None,
        type="ACCREC",
        status=status,
        sub_total=10 * quantity,
        total_tax=0,
        total=10 * quantity,
        amount_due=0,
        amount_paid=0,
        currency_code=None,
        date=date(2026, 12, 1),
        due_date=None,
        fully_paid_on_date=None,
        updated_date_utc=datetime.now(UTC),
        line_items=[
            SimpleNamespace(
                line_item_id=f"{INVOICE_ID}-line",
                description="Dry gin",
                item_code=None,
                quantity=quantity,
                unit_amount=10,
                line_amount=10 * quantity,
                account_code="200",
                tax_type="OUTPUT2",
                tax_amount=0,
                discount_rate=None,
                tracking=None,
            )
        ],
    )


def _sync(db, org_id, monkeypatch, invoice):
    """A full Xero sync against a faked Xero that holds just ``invoice``."""
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "get_all_contacts", lambda self, **kw: [])
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "get_all_invoices", lambda self, **kw: [invoice])
    monkeypatch.setattr(xero_api_client_module.XeroAPIClient, "fetch_all_credit_notes", lambda self, **kw: [])
    result = XeroSyncService(db).full_sync(org_id, triggered_by="test")
    assert not result.errors, result.errors
    db.expire_all()
    return result


def _batches(db, org_id, *quantities):
    inventory = InventoryRepository(db)
    lots = [
        inventory.create_inventory_item(
            org_id,
            name=PRODUCT,
            quantity=str(quantity),
            unit="each",
            inventory_type="final_product",
            extra_data={"batch_number": number},
        )
        for number, quantity in enumerate(quantities, start=1)
    ]
    db.add(
        ProductMapping(
            org_id=org_id,
            biz_e_product_name=PRODUCT,
            biz_e_source_output_id=link_product(db, org_id, PRODUCT),
            xero_description_pattern="Dry gin",
            match_type="exact",
        )
    )
    db.commit()
    return [lot.id for lot in lots]


def _qty(db, item_id) -> Decimal:
    db.expire_all()
    return Decimal(str(db.get(InventoryItem, item_id).quantity))


def _allocations(db, org_id):
    return {
        a.inventory_item_id: a
        for a in db.query(SalesFifoAllocation).filter(
            SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.xero_invoice_id == INVOICE_ID
        )
    }


def _return(db, org_id, allocation_id, condition, quantity):
    ret = sales_returns.record_return(
        db,
        org_id,
        None,
        condition=condition,
        quantity=quantity,
        received_on=date(2026, 12, 2),
        allocation_id=allocation_id,
    )
    db.commit()
    return ret


@pytest.mark.parametrize(
    ("condition", "batch_after_return", "batch_after_void"),
    [
        # 2 of 6 came back into the batch (4 + 2); the void puts back the 4 the customer kept.
        ("resaleable", "6", "10"),
        # 2 came back damaged, as a held lot of their own; the batch gets back only the other 4.
        ("damaged", "4", "8"),
        # 2 came back broken and were written off; they are gone, not back in the batch.
        ("destroyed", "4", "8"),
    ],
)
def test_voiding_in_xero_after_a_return_puts_back_only_the_units_the_customer_kept(
    db, org, monkeypatch, condition, batch_after_return, batch_after_void
):
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)

    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    assert _qty(db, lot_id) == Decimal("4")
    allocation = _allocations(db, org.id)[lot_id]

    ret = _return(db, org.id, allocation.id, condition, "2")
    assert _qty(db, lot_id) == Decimal(batch_after_return)
    returned_lot = ret.resulting_lot_id
    returned_lot_qty = _qty(db, returned_lot)

    _sync(db, org.id, monkeypatch, _xero_sale("VOIDED", 6))

    assert _qty(db, lot_id) == Decimal(batch_after_void)
    # The return stands as recorded: a lot of its own (damaged, destroyed) is untouched by the
    # void, and the return stays on the ledger.
    if returned_lot != lot_id:
        assert _qty(db, returned_lot) == returned_lot_qty
    assert db.query(SalesReturn).filter(SalesReturn.org_id == org.id, SalesReturn.id == ret.id).count() == 1
    # The voided sale no longer holds any batch.
    assert _allocations(db, org.id) == {}
    # Every unit is accounted for once: what's in stock plus what was written off is what was made.
    written_off = sum(
        (Decimal(str(w.quantity_wasted)) for w in db.query(InventoryWastage).filter(InventoryWastage.org_id == org.id)),
        Decimal("0"),
    )
    on_hand = sum(
        (Decimal(str(i.quantity)) for i in db.query(InventoryItem).filter(InventoryItem.org_id == org.id)),
        Decimal("0"),
    )
    assert on_hand + written_off == Decimal("10")


def test_a_void_puts_back_each_batch_less_what_came_back_from_that_batch(db, org, monkeypatch):
    """FIFO split the sale over two batches; returns are counted per sale line, not pooled."""
    _connect(db, org.id)
    first, second = _batches(db, org.id, 3, 10)

    _sync(db, org.id, monkeypatch, _xero_sale("PAID", 8))
    assert (_qty(db, first), _qty(db, second)) == (Decimal("0"), Decimal("5"))
    allocations = _allocations(db, org.id)
    assert allocations[first].quantity == Decimal("3") and allocations[second].quantity == Decimal("5")

    # All 3 from the first batch came back (in two returns); 1 of the 5 from the second.
    _return(db, org.id, allocations[first].id, "resaleable", "1")
    _return(db, org.id, allocations[first].id, "resaleable", "2")
    _return(db, org.id, allocations[second].id, "resaleable", "1")
    assert (_qty(db, first), _qty(db, second)) == (Decimal("3"), Decimal("6"))

    result = _sync(db, org.id, monkeypatch, _xero_sale("VOIDED", 8))

    assert (_qty(db, first), _qty(db, second)) == (Decimal("3"), Decimal("10"))
    assert _allocations(db, org.id) == {}
    assert result.success


def test_a_void_with_no_return_still_puts_back_the_whole_sale(db, org, monkeypatch):
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    assert _qty(db, lot_id) == Decimal("4")

    _sync(db, org.id, monkeypatch, _xero_sale("VOIDED", 6))

    assert _qty(db, lot_id) == Decimal("10")
    assert _allocations(db, org.id) == {}
