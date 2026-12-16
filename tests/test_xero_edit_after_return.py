"""wb XERO-EDIT-AFTER-RETURN: a Xero sale line edited after a customer return moves only the units
the customer still had.

A customer return already moved its units (back into the batch, into a held lot, or onto the
wastage register). When the invoice line's quantity is later edited in Xero, the sync re-matches
the line: it must put back only the units that never came back, and the units already returned
stay counted against the line, so a later void, edit or return doesn't count them a second time.
"""

from decimal import Decimal

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_wastage import InventoryWastage
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.services import sales_returns
from tests import test_crm as crm_fixtures
from tests.test_crm_contact_sync import _connect
from tests.test_xero_void_after_return import (
    INVOICE_ID,
    _batches,
    _qty,
    _return,
    _sync,
    _xero_sale,
    cleanup,  # noqa: F401  (autouse: clears this org's sales, returns and stock after each test)
)

db = crm_fixtures.db
org = crm_fixtures.org


def _line(db, org_id) -> list[SalesFifoAllocation]:
    db.expire_all()
    return (
        db.query(SalesFifoAllocation)
        .filter(SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.xero_invoice_id == INVOICE_ID)
        .all()
    )


def _sold(db, org_id) -> Decimal:
    return sum((Decimal(str(a.quantity)) for a in _line(db, org_id)), Decimal("0"))


def _accounted(db, org_id) -> Decimal:
    """Stock on hand + written off + what the customer still holds: always what was made."""
    written_off = sum(
        (Decimal(str(w.quantity_wasted)) for w in db.query(InventoryWastage).filter(InventoryWastage.org_id == org_id)),
        Decimal("0"),
    )
    on_hand = sum(
        (Decimal(str(i.quantity)) for i in db.query(InventoryItem).filter(InventoryItem.org_id == org_id)),
        Decimal("0"),
    )
    returned = sum(
        (Decimal(str(r.quantity)) for r in db.query(SalesReturn).filter(SalesReturn.org_id == org_id)),
        Decimal("0"),
    )
    with_customer = _sold(db, org_id) - returned
    return on_hand + written_off + with_customer


def test_editing_a_returned_line_up_in_xero_takes_only_the_extra_units(db, org, monkeypatch):
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    (allocation,) = _line(db, org.id)
    _return(db, org.id, allocation.id, "resaleable", "2")
    assert _qty(db, lot_id) == Decimal("6")

    # The invoice now says 7 were sold: the customer got one more, and still holds 7 - 2 = 5.
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 7))
    assert _qty(db, lot_id) == Decimal("5")
    assert _sold(db, org.id) == Decimal("7")
    assert _accounted(db, org.id) == Decimal("10")

    # The next sync leaves the edited line alone.
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 7))
    assert _qty(db, lot_id) == Decimal("5")

    # Voiding it later puts back the 5 the customer had, not 7.
    _sync(db, org.id, monkeypatch, _xero_sale("VOIDED", 7))
    assert _qty(db, lot_id) == Decimal("10")
    assert _line(db, org.id) == []


def test_editing_a_returned_line_down_in_xero_puts_back_only_unreturned_units(db, org, monkeypatch):
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    (allocation,) = _line(db, org.id)
    _return(db, org.id, allocation.id, "resaleable", "2")

    # Now 5 sold; with 2 back, the customer holds 3.
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 5))
    assert _qty(db, lot_id) == Decimal("7")
    assert _accounted(db, org.id) == Decimal("10")

    _sync(db, org.id, monkeypatch, _xero_sale("VOIDED", 5))
    assert _qty(db, lot_id) == Decimal("10")


def test_a_damaged_return_stays_in_its_held_lot_through_an_edit(db, org, monkeypatch):
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    (allocation,) = _line(db, org.id)
    ret = _return(db, org.id, allocation.id, "damaged", "2")
    held = ret.resulting_lot_id
    assert (_qty(db, lot_id), _qty(db, held)) == (Decimal("4"), Decimal("2"))

    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 7))
    assert (_qty(db, lot_id), _qty(db, held)) == (Decimal("3"), Decimal("2"))
    assert _accounted(db, org.id) == Decimal("10")

    _sync(db, org.id, monkeypatch, _xero_sale("VOIDED", 7))
    assert (_qty(db, lot_id), _qty(db, held)) == (Decimal("8"), Decimal("2"))


def test_an_edit_keeps_returns_per_batch_when_fifo_split_the_sale(db, org, monkeypatch):
    _connect(db, org.id)
    first, second = _batches(db, org.id, 3, 10)
    _sync(db, org.id, monkeypatch, _xero_sale("PAID", 8))
    by_lot = {a.inventory_item_id: a for a in _line(db, org.id)}
    _return(db, org.id, by_lot[first].id, "resaleable", "3")  # all of the first batch came back
    _return(db, org.id, by_lot[second].id, "resaleable", "1")
    assert (_qty(db, first), _qty(db, second)) == (Decimal("3"), Decimal("6"))

    # 9 sold now; 4 came back, so the customer holds 5.
    _sync(db, org.id, monkeypatch, _xero_sale("PAID", 9))
    assert _qty(db, first) + _qty(db, second) == Decimal("8")
    assert _sold(db, org.id) == Decimal("9")
    assert _accounted(db, org.id) == Decimal("13")

    _sync(db, org.id, monkeypatch, _xero_sale("VOIDED", 9))
    assert (_qty(db, first), _qty(db, second)) == (Decimal("3"), Decimal("10"))


def test_a_returned_line_still_takes_only_what_is_left_to_return_after_an_edit(db, org, monkeypatch):
    """Units returned before the edit still count against the line: the customer can't send
    back more than they hold."""
    _connect(db, org.id)
    _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    (allocation,) = _line(db, org.id)
    _return(db, org.id, allocation.id, "resaleable", "2")
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 7))

    left = {
        a.id: Decimal(str(a.quantity)) - sales_returns._returned_on_allocation(db, org.id, a.id)
        for a in _line(db, org.id)
    }
    assert sum(left.values(), Decimal("0")) == Decimal("5")


def test_an_edit_below_what_came_back_leaves_the_line_for_review(db, org, monkeypatch):
    """Invoice cut to 1 after 2 came back: Xero and the returns disagree. Nothing moves, every sync."""
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    (allocation,) = _line(db, org.id)
    _return(db, org.id, allocation.id, "resaleable", "2")

    for _ in range(2):
        _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 1))
        assert _qty(db, lot_id) == Decimal("6")
        assert _sold(db, org.id) == Decimal("6")


def test_a_manually_assigned_line_with_a_return_is_held_when_edited(db, org, monkeypatch):
    """Manual matching re-picks a whole line's batches; a line part-returned can't be re-picked
    that way, so the edit waits for review and nothing moves (the returns stay attached)."""
    from app.features.crm.models.sales_traceability_config import SalesTraceabilityConfig

    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    (allocation,) = _line(db, org.id)
    _return(db, org.id, allocation.id, "resaleable", "2")
    config = db.query(SalesTraceabilityConfig).filter(SalesTraceabilityConfig.org_id == org.id).one_or_none()
    if config is None:
        config = SalesTraceabilityConfig(org_id=org.id)
        db.add(config)
    config.matching_strategy = "manual"
    db.commit()
    try:
        _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 7))
        assert _qty(db, lot_id) == Decimal("6")
        assert [a.id for a in _line(db, org.id)] == [allocation.id]
        assert _sold(db, org.id) == Decimal("6")
    finally:
        db.rollback()
        db.query(SalesTraceabilityConfig).filter(SalesTraceabilityConfig.org_id == org.id).delete()
        db.commit()
