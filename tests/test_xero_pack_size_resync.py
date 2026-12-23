"""wb XERO-PACK-SIZE-RESYNC: a Xero re-sync after a pack-size edit leaves past sales on the batches
they took.

A "Case of 6" mapping makes a Xero line of 2 take 12 bottles. If the owner later sets that
mapping to 1 (a new single-bottle product, or a correction going forward), a re-sync of the same
invoice used to re-match the line at the new size: 10 bottles went back into the batch that the
customer still has. A line's sale lines now record the size they were matched at, so a re-sync
whose Xero quantity hasn't changed leaves them be. A real change of the line's quantity in Xero is
a fresh match of that line, at the mapping's size now (as a biz-e invoice edit is, !852).
"""

from decimal import Decimal

import pytest

from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from tests import test_xero_void_after_return as harness
from tests.test_crm_contact_sync import _connect

db = harness.db
org = harness.org
cleanup = harness.cleanup  # autouse: purges lots, sale lines, events, invoices and mappings
INVOICE_ID = harness.INVOICE_ID
PRODUCT = harness.PRODUCT


def _set_pack_size(db, org_id, size):
    mapping = db.query(ProductMapping).filter_by(org_id=org_id, biz_e_product_name=PRODUCT).one()
    mapping.units_per_line = size
    db.commit()


def _line_total(db, org_id) -> Decimal:
    db.expire_all()
    return sum(
        (
            Decimal(str(a.quantity))
            for a in db.query(SalesFifoAllocation).filter(
                SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.xero_invoice_id == INVOICE_ID
            )
        ),
        Decimal("0"),
    )


@pytest.fixture
def two_cases_sold(db, org, monkeypatch):
    """A Xero invoice sold 2 cases of 6 from a batch of 20: 8 left, 12 on the sale line."""
    _connect(db, org.id)
    (lot_id,) = harness._batches(db, org.id, 20)
    _set_pack_size(db, org.id, 6)
    harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 2))
    assert harness._qty(db, lot_id) == Decimal("8")
    assert _line_total(db, org.id) == Decimal("12")
    return lot_id


def test_a_resync_after_a_pack_size_edit_keeps_the_sale_on_its_batches(db, org, monkeypatch, two_cases_sold):
    lot_id = two_cases_sold
    _set_pack_size(db, org.id, 1)

    # The same invoice comes back from Xero (any later sync), and matching is re-run by hand.
    harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 2))
    assert harness._qty(db, lot_id) == Decimal("8")
    assert _line_total(db, org.id) == Decimal("12")
    SalesTraceabilityService(db).reconcile_org(org.id)
    db.commit()
    assert harness._qty(db, lot_id) == Decimal("8")
    assert _line_total(db, org.id) == Decimal("12")

    # Nor is it listed as a sale whose batches don't add up.
    queue = SalesTraceabilityService(db).review_queue(org.id)
    assert [row for row in queue["unmatched"] if row["invoice_id"] == INVOICE_ID] == []


def test_a_real_quantity_change_in_xero_rematches_at_the_size_now(db, org, monkeypatch, two_cases_sold):
    lot_id = two_cases_sold
    _set_pack_size(db, org.id, 1)

    # Xero now sells 3 on the line: a fresh match of it, at one bottle each.
    harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 3))
    assert harness._qty(db, lot_id) == Decimal("17")
    assert _line_total(db, org.id) == Decimal("3")

    # And that new match is then stable at its own size, even after another pack-size edit.
    _set_pack_size(db, org.id, 6)
    harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 3))
    assert harness._qty(db, lot_id) == Decimal("17")


def test_a_void_after_a_pack_size_edit_puts_back_what_the_sale_took(db, org, monkeypatch, two_cases_sold):
    lot_id = two_cases_sold
    _set_pack_size(db, org.id, 1)
    harness._sync(db, org.id, monkeypatch, harness._xero_sale("VOIDED", 2))
    assert harness._qty(db, lot_id) == Decimal("20")
    assert _line_total(db, org.id) == Decimal("0")


def test_batches_chosen_by_hand_keep_their_size_through_a_resync(db, org, monkeypatch):
    """Manual matching: the owner picks batches for 2 cases of 6; a later pack-size edit and re-sync
    leave the 12 where the owner put them, instead of sending the line back to be picked again."""
    from tests.test_xero_edit_after_return import _assign, _matching, _unmatched

    _connect(db, org.id)
    (lot_id,) = harness._batches(db, org.id, 20)
    _set_pack_size(db, org.id, 6)
    with _matching(db, org.id, matching_strategy="manual"):
        harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 2))
        (row,) = _unmatched(db, org.id)
        assert row["quantity"] == "12"
        _assign(db, org.id, [(lot_id, 12)])
        assert harness._qty(db, lot_id) == Decimal("8")

        _set_pack_size(db, org.id, 1)
        harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 2))
        assert harness._qty(db, lot_id) == Decimal("8")
        assert _line_total(db, org.id) == Decimal("12")
        assert _unmatched(db, org.id) == []


def test_migration_backfills_each_sale_line_with_its_mappings_size_and_reverses(db, org, monkeypatch):
    """Lines matched before sizes were recorded take their mapping's size now, which every line's
    match agrees with (matching keeps quantity x size), so a later pack-size edit can't move them."""
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import text

    from app.core.db.migrations.versions import sale_line_pack_size_001 as migration

    _connect(db, org.id)
    harness._batches(db, org.id, 20)
    _set_pack_size(db, org.id, 6)
    harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 2))
    db.commit()
    with db.bind.connect() as conn:
        transaction = conn.begin()
        try:
            # Later migrations' cache triggers wait for the commit, and this alters the table before one.
            conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()
                columns = conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'crm_sales_fifo_allocations' AND column_name = 'units_per_line'"
                    )
                ).all()
                assert columns == []
                migration.upgrade()
            sizes = conn.execute(
                text("SELECT units_per_line FROM crm_sales_fifo_allocations WHERE org_id = :org"), {"org": org.id}
            ).scalars()
            assert set(sizes) == {6}

            # Codex on !874: the size was edited to 1 before this shipped, with no sync since. 12
            # bottles held for 2 x 1 proves nothing about the size sold at: left unknown, not 1.
            with Operations.context(MigrationContext.configure(conn)):
                migration.downgrade()
                conn.execute(
                    text("UPDATE product_mappings SET units_per_line = 1 WHERE org_id = :org"), {"org": org.id}
                )
                migration.upgrade()
            sizes = conn.execute(
                text("SELECT units_per_line FROM crm_sales_fifo_allocations WHERE org_id = :org"), {"org": org.id}
            ).scalars()
            assert set(sizes) == {None}
        finally:
            transaction.rollback()


def _recorded_sizes(db, org_id) -> set:
    db.expire_all()
    return {
        a.units_per_line
        for a in db.query(SalesFifoAllocation).filter(
            SalesFifoAllocation.org_id == org_id, SalesFifoAllocation.xero_invoice_id == INVOICE_ID
        )
    }


def test_an_equal_total_edit_records_the_new_size_so_a_later_sync_keeps_it(db, org, monkeypatch, two_cases_sold):
    """Codex on !874: 2 x 6 sold; the size becomes 2 and Xero's quantity 6, still 12 bottles. Nothing
    moves, but the line is now a sale of 6 x 2: a later size edit and sync must leave the 12 alone."""
    lot_id = two_cases_sold
    _set_pack_size(db, org.id, 2)
    harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 6))
    assert harness._qty(db, lot_id) == Decimal("8")
    assert _recorded_sizes(db, org.id) == {2}

    _set_pack_size(db, org.id, 1)
    harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 6))
    assert harness._qty(db, lot_id) == Decimal("8")
    assert _line_total(db, org.id) == Decimal("12")


def test_a_later_real_change_after_an_equal_total_edit_matches_at_the_size_then(db, org, monkeypatch, two_cases_sold):
    """Codex's second case: 2 x 6, then size 1 and Xero 12 (equal), then Xero 2: a sale of 2 bottles."""
    lot_id = two_cases_sold
    _set_pack_size(db, org.id, 1)
    harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 12))
    assert harness._qty(db, lot_id) == Decimal("8")
    assert _recorded_sizes(db, org.id) == {1}

    harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 2))
    assert harness._qty(db, lot_id) == Decimal("18")
    assert _line_total(db, org.id) == Decimal("2")


def test_a_line_whose_size_is_unknown_is_held_for_the_owner_not_rematched(db, org, monkeypatch, two_cases_sold):
    """A line from before sizes were recorded whose bottles don't agree with the size now (the size
    was edited before this shipped): nothing proves which size it sold at, so the sync moves nothing
    and the matching queue lists it for the owner to choose its batches."""
    lot_id = two_cases_sold
    db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).update({"units_per_line": None})
    db.commit()
    _set_pack_size(db, org.id, 1)

    harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 2))
    assert harness._qty(db, lot_id) == Decimal("8")
    assert _line_total(db, org.id) == Decimal("12")
    (row,) = [
        r for r in SalesTraceabilityService(db).review_queue(org.id)["unmatched"] if r["invoice_id"] == INVOICE_ID
    ]
    assert (row["reason"], row["quantity"], row["available"]) == ("allocation_mismatch", "2", "12")
    assert row["size_unknown"] is True

    # The owner picks the batch for the 2 bottles: the other 10 go back, and the size is recorded.
    from tests.test_xero_edit_after_return import _assign

    _assign(db, org.id, [(lot_id, 2)])
    assert harness._qty(db, lot_id) == Decimal("18")
    assert _recorded_sizes(db, org.id) == {1}


def test_a_legacy_line_that_agrees_with_its_size_adopts_it_on_the_next_sync(db, org, monkeypatch, two_cases_sold):
    lot_id = two_cases_sold
    db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).update({"units_per_line": None})
    db.commit()
    harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 2))
    assert _recorded_sizes(db, org.id) == {6}
    _set_pack_size(db, org.id, 1)
    harness._sync(db, org.id, monkeypatch, harness._xero_sale("AUTHORISED", 2))
    assert harness._qty(db, lot_id) == Decimal("8")
