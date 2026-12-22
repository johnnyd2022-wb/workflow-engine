"""wb MATCH-PARTIAL-RETURN: manual matching re-picks only the units of a partly returned sale line
that the customer still holds, onto any batch, and keeps the returns ledger intact through a later
Xero void."""

from decimal import Decimal

import pytest

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_wastage import InventoryWastage
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from tests import test_crm as crm_fixtures
from tests.test_crm_contact_sync import _connect
from tests.test_xero_edit_after_return import (
    _accounted,
    _assign,
    _candidates,
    _line,
    _matching,
    _sold,
    _unmatched,
)
from tests.test_xero_void_after_return import (
    _batches,
    _qty,
    _return,
    _sync,
    _xero_sale,
    cleanup,  # noqa: F401  (autouse)
)

db = crm_fixtures.db
org = crm_fixtures.org


def _on_hand_and_written_off(db, org_id) -> Decimal:
    db.expire_all()
    on_hand = sum((Decimal(str(i.quantity)) for i in db.query(InventoryItem).filter_by(org_id=org_id)), Decimal(0))
    wasted = sum(
        (Decimal(str(w.quantity_wasted)) for w in db.query(InventoryWastage).filter_by(org_id=org_id)), Decimal(0)
    )
    return on_hand + wasted


@pytest.mark.parametrize(("condition", "a_after_return"), [("resaleable", "6"), ("damaged", "4"), ("destroyed", "4")])
def test_a_partly_returned_manual_line_is_moved_to_another_batch_for_its_unreturned_units(
    db, org, monkeypatch, condition, a_after_return
):
    _connect(db, org.id)
    lot_a, lot_b = _batches(db, org.id, 10, 10)
    with _matching(db, org.id, matching_strategy="manual"):
        _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
        (row,) = _unmatched(db, org.id)
        assert row["quantity"] == "6"
        _assign(db, org.id, [(lot_a, 6)])
        (allocation,) = _line(db, org.id)
        ret = _return(db, org.id, allocation.id, condition, "2")
        assert _qty(db, lot_a) == Decimal(a_after_return)
        made = Decimal("20")
        assert _accounted(db, org.id) == made

        # Change batch: the picker offers the 4 the customer still holds on batch A, and B's 10.
        assert _candidates(db, org.id)[str(lot_a)][0] == str(Decimal(a_after_return) + 4)
        # Re-picking all 6 would drop the returned 2 off the sale: refused, nothing moves.
        with pytest.raises(ValueError, match="other 4"):
            _assign(db, org.id, [(lot_b, 6)])
        assert _qty(db, lot_a) == Decimal(a_after_return)

        _assign(db, org.id, [(lot_b, 4)])
        assert _qty(db, lot_a) == Decimal(a_after_return) + 4
        assert _qty(db, lot_b) == Decimal("6")
        assert _sold(db, org.id) == Decimal("6")
        # The return still points at the sale line it came off, which keeps its 2.
        kept = {a.inventory_item_id: Decimal(str(a.quantity)) for a in _line(db, org.id)}
        assert kept == {lot_a: Decimal("2"), lot_b: Decimal("4")}
        assert db.get(SalesReturn, ret.id).allocation_id == allocation.id
        assert _accounted(db, org.id) == made
        assert _unmatched(db, org.id) == []

        # A sync with nothing changed leaves the re-pick alone; a void puts back only B's 4.
        _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
        assert _qty(db, lot_b) == Decimal("6")
        _sync(db, org.id, monkeypatch, _xero_sale("VOIDED", 6))
        assert _qty(db, lot_a) == Decimal(a_after_return) + 4
        assert _qty(db, lot_b) == Decimal("10")
        assert db.query(SalesReturn).filter(SalesReturn.org_id == org.id).count() == 1
        # Nothing is with the customer any more: what's in stock plus what was written off is what was made.
        assert _on_hand_and_written_off(db, org.id) == made


def test_a_fully_returned_manual_line_has_nothing_to_re_pick(db, org, monkeypatch):
    _connect(db, org.id)
    lot_a, lot_b = _batches(db, org.id, 10, 10)
    with _matching(db, org.id, matching_strategy="manual"):
        _sync(db, org.id, monkeypatch, _xero_sale("AUTHORISED", 6))
        _assign(db, org.id, [(lot_a, 6)])
        (allocation,) = _line(db, org.id)
        _return(db, org.id, allocation.id, "resaleable", "6")
        with pytest.raises(ValueError):
            _assign(db, org.id, [(lot_b, 1)])
        assert (_qty(db, lot_a), _qty(db, lot_b)) == (Decimal("10"), Decimal("10"))
        assert SalesTraceabilityService(db).review_queue(org.id)["unmatched"] == []
