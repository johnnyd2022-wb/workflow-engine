"""wb XERO-EDIT-AFTER-RETURN: a Xero sale line edited after a customer return moves only the units
the customer still had.

A customer return already moved its units (back into the batch, into a held lot, or onto the
wastage register). When the invoice line's quantity is later edited in Xero, the sync re-matches
the line: it must put back only the units that never came back, and the units already returned
stay counted against the line, so a later void, edit or return doesn't count them a second time.
"""

from contextlib import contextmanager
from decimal import Decimal

import pytest

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_wastage import InventoryWastage
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.models.sales_traceability_config import SalesTraceabilityConfig
from app.features.crm.services import sales_returns
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from tests import test_crm as crm_fixtures
from tests.product_outputs import link_product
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


@contextmanager
def _matching(db, org_id, **fields):
    """This org's matching settings for the test, put back after."""
    config = db.query(SalesTraceabilityConfig).filter(SalesTraceabilityConfig.org_id == org_id).one_or_none()
    if config is None:
        config = SalesTraceabilityConfig(org_id=org_id)
        db.add(config)
    for name, value in fields.items():
        setattr(config, name, value)
    db.commit()
    try:
        yield
    finally:
        db.rollback()
        db.query(SalesTraceabilityConfig).filter(SalesTraceabilityConfig.org_id == org_id).delete()
        db.commit()


def _unmatched(db, org_id) -> list[dict]:
    db.expire_all()
    return [r for r in SalesTraceabilityService(db).review_queue(org_id)["unmatched"] if r["invoice_id"] == INVOICE_ID]


def _assign(db, org_id, picks):
    """The /matching/assign handler's service call, committed as the route does (rolled back on refusal)."""
    try:
        created = SalesTraceabilityService(db).assign_line(
            org_id,
            INVOICE_ID,
            f"{INVOICE_ID}-line",
            [{"inventory_item_id": str(lot), "quantity": str(q)} for lot, q in picks],
        )
        db.commit()
        return created
    except ValueError:
        db.rollback()
        raise


def test_an_edit_that_fifo_cannot_fill_leaves_the_returned_line_as_it_was(db, org, monkeypatch):
    """Codex on !853: 10 made, 6 sold, 2 back, so 6 on hand. Xero now says 13 sold: 11 more than came
    back, and only 10 would be on hand once the customer's 4 were put back. The edit can't be filled,
    so it must not happen at all: the 4 the customer still holds stay on their sale line, not on the
    shelf where the next invoice could take them."""
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    (allocation,) = _line(db, org.id)
    _return(db, org.id, allocation.id, "resaleable", "2")
    assert _qty(db, lot_id) == Decimal("6")

    for _ in range(2):
        _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 13))
        assert _qty(db, lot_id) == Decimal("6")
        assert [(a.id, Decimal(str(a.quantity))) for a in _line(db, org.id)] == [(allocation.id, Decimal("6"))]
        assert _accounted(db, org.id) == Decimal("10")

    # Voiding it still puts back just the 4 the customer had.
    _sync(db, org.id, monkeypatch, _xero_sale("VOIDED", 13))
    assert _qty(db, lot_id) == Decimal("10")


def test_reassigning_a_reviewed_edit_keeps_the_returned_units(db, org, monkeypatch):
    """Codex on !853: 14 made, 6 sold, 2 back; a hybrid sync with a non-exact match edits the line to
    7 and puts it up for review. "Change batch" re-picked all 7, which undid the returned 2 along with
    the rest, and the void then left the batch at 16. Now the returned 2 stay on their sale line and
    the re-pick chooses batches only for the other 5."""
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 14)
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    (allocation,) = _line(db, org.id)
    _return(db, org.id, allocation.id, "resaleable", "2")
    db.query(ProductMapping).filter(ProductMapping.org_id == org.id).update({"match_type": "contains"})
    db.commit()

    with _matching(db, org.id, matching_strategy="hybrid", strict_mapping=False):
        _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 7))
        assert {a.status for a in _line(db, org.id)} == {"pending_review"}
        assert _qty(db, lot_id) == Decimal("9")  # 14 - 6 + 2, then 4 back and 5 more taken
        (entry,) = [e for e in SalesTraceabilityService(db).review_queue(org.id)["pending_review"]]
        assert entry["returned"] == "2"

        # Re-picking all 7 would drop the returned 2 off the sale: refused, nothing moves.
        with pytest.raises(ValueError, match="other 5"):
            _assign(db, org.id, [(lot_id, 7)])
        assert _qty(db, lot_id) == Decimal("9")

        _assign(db, org.id, [(lot_id, 5)])
        assert _qty(db, lot_id) == Decimal("9")
        assert _sold(db, org.id) == Decimal("7")
        assert {a.status for a in _line(db, org.id)} == {"confirmed"}
        assert _accounted(db, org.id) == Decimal("14")

        _sync(db, org.id, monkeypatch, _xero_sale("VOIDED", 7))
        assert _qty(db, lot_id) == Decimal("14")


def test_a_held_product_change_is_listed_for_review_though_the_quantity_agrees(db, org, monkeypatch):
    """Codex on !853: a six-unit line with two back, changed in Xero to another product, still six.
    The sync holds it (the returns were the old product), and the matching queue must say so, even
    though the batches still add up to the line's quantity."""
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    other = InventoryRepository(db).create_inventory_item(
        org.id, name="Pink gin 700ml - final product", quantity="10", unit="each", inventory_type="final_product"
    )
    db.add(
        ProductMapping(
            org_id=org.id,
            biz_e_product_name="Pink gin 700ml - final product",
            biz_e_source_output_id=link_product(db, org.id, "Pink gin 700ml - final product"),
            xero_description_pattern="Pink gin",
            match_type="exact",
        )
    )
    db.commit()
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    (allocation,) = _line(db, org.id)
    _return(db, org.id, allocation.id, "resaleable", "2")

    pink = _xero_sale("AUTHORISED", 6)
    pink.line_items[0].description = "Pink gin"
    _sync(db, org.id, monkeypatch, pink)
    assert (_qty(db, lot_id), _qty(db, other.id)) == (Decimal("6"), Decimal("10"))
    (row,) = _unmatched(db, org.id)
    assert (row["reason"], row["conflict"], row["returned"]) == ("returned_conflict", "product_changed", "2")
    assert "Pink gin" in row["message"] and "Dry gin" in row["message"]

    # Picking batches for it is refused too: the returns are of the other product.
    with pytest.raises(ValueError, match="another product"):
        _assign(db, org.id, [(other.id, 4)])
    assert (_qty(db, lot_id), _qty(db, other.id)) == (Decimal("6"), Decimal("10"))

    # Put back as it was in Xero, the line stands again and leaves the queue.
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    assert _unmatched(db, org.id) == []
    assert _qty(db, lot_id) == Decimal("6")


def test_an_edit_below_what_came_back_is_listed_for_review(db, org, monkeypatch):
    _connect(db, org.id)
    _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    (allocation,) = _line(db, org.id)
    _return(db, org.id, allocation.id, "resaleable", "2")
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 1))
    (row,) = _unmatched(db, org.id)
    assert (row["reason"], row["conflict"]) == ("returned_conflict", "fewer_than_returned")


def test_a_held_manual_edit_is_finished_by_choosing_batches_for_the_rest(db, org, monkeypatch):
    """Manual matching, 6 sold and 2 back, edited to 7: the queue asks for batches for the 5 not
    returned (not a re-run that holds it again), and choosing them keeps the returned 2 attached."""
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 10)
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    (allocation,) = _line(db, org.id)
    _return(db, org.id, allocation.id, "resaleable", "2")

    with _matching(db, org.id, matching_strategy="manual"):
        _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 7))
        (row,) = _unmatched(db, org.id)
        assert (row["reason"], row["conflict"], row["to_pick"]) == ("returned_conflict", "pick_batches", "5")

        _assign(db, org.id, [(lot_id, 5)])
        assert _qty(db, lot_id) == Decimal("5")  # 6 on hand, the customer's 4 back, 5 taken
        assert _sold(db, org.id) == Decimal("7")
        assert _unmatched(db, org.id) == []
        _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 7))
        assert _qty(db, lot_id) == Decimal("5")

        _sync(db, org.id, monkeypatch, _xero_sale("VOIDED", 7))
        assert _qty(db, lot_id) == Decimal("10")


def _candidates(db, org_id, *, line: bool = True) -> dict:
    """The /matching/candidates handler's service call, for this sale's line or (``line=False``) bare."""
    db.expire_all()
    output_id = db.query(ProductMapping.biz_e_source_output_id).filter(ProductMapping.org_id == org_id).scalar()
    kwargs = {"invoice_id": INVOICE_ID, "line_key": f"{INVOICE_ID}-line"} if line else {}
    return {
        b["inventory_item_id"]: (b["available"], b["available_from_sale"])
        for b in SalesTraceabilityService(db).lot_candidates(org_id, output_id, **kwargs)
    }


def test_choose_batch_offers_the_batch_the_sale_already_holds_though_none_is_on_hand(db, org, monkeypatch):
    """Codex on !853: manual matching, 6 made and all 6 sold, 2 back broken and written off, then the
    sale edited to 5. Choose batch asks for 3, but the batch has nothing on hand: the 4 the customer
    still holds come back to it when the batches are chosen, so the picker must offer those 4."""
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 6)
    _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
    (allocation,) = _line(db, org.id)
    _return(db, org.id, allocation.id, "destroyed", "2")
    assert _qty(db, lot_id) == Decimal("0")

    with _matching(db, org.id, matching_strategy="manual"):
        _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 5))
        (row,) = _unmatched(db, org.id)
        assert (row["conflict"], row["to_pick"]) == ("pick_batches", "3")

        assert _candidates(db, org.id, line=False) == {}  # nothing on the shelf for any other sale
        assert _candidates(db, org.id) == {str(lot_id): ("4", "4")}

        _assign(db, org.id, [(lot_id, 3)])
        assert _qty(db, lot_id) == Decimal("1")
        assert _sold(db, org.id) == Decimal("5")
        assert _unmatched(db, org.id) == []
        assert _accounted(db, org.id) == Decimal("6")


def test_change_batch_offers_the_batch_a_review_used_up(db, org, monkeypatch):
    """Codex on !853: a hybrid match up for review took the last 6 of its batch. Change batch must
    still offer that batch (the 6 are freed when the owner re-picks), not an empty picker."""
    _connect(db, org.id)
    (lot_id,) = _batches(db, org.id, 6)
    db.query(ProductMapping).filter(ProductMapping.org_id == org.id).update({"match_type": "contains"})
    db.commit()

    with _matching(db, org.id, matching_strategy="hybrid", strict_mapping=False):
        _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
        assert {a.status for a in _line(db, org.id)} == {"pending_review"}
        assert _qty(db, lot_id) == Decimal("0")

        assert _candidates(db, org.id, line=False) == {}
        assert _candidates(db, org.id) == {str(lot_id): ("6", "6")}

        _assign(db, org.id, [(lot_id, 6)])
        assert _qty(db, lot_id) == Decimal("0")
        assert {a.status for a in _line(db, org.id)} == {"confirmed"}
