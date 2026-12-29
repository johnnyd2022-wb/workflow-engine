"""An invoice's date corrected into a period already lodged: the next entry carries the sale, once
(EXCISE-REDATED-SALE-LOST). One site, through the real Xero sync. A biz-e
invoice: ``test_excise_redated_bize_invoice.py``."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import random
from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.stock_location import StockLocation, StockTransfer
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.modules.nz_alcohol import excise
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from scripts.excise_redated_sales import redated_sales
from tests.test_excise_duty_paid import charged
from tests.test_excise_edited_sales import (  # noqa: F401
    DECEMBER,
    FEBRUARY,
    JANUARY,
    MARCH,
    _sync,
    _xero_sale,
    books,
    cleanup,
    db,
    org,
)

DAY = date(2026, 12, 20)
MONTHS = (DECEMBER, JANUARY, FEBRUARY, MARCH)


def sync(books, day, quantity=6, status="AUTHORISED"):
    """INV-900 as Xero has it now."""
    sale = _xero_sale(status, quantity)
    sale.date = day
    _sync(books.db, books.org.id, books.monkeypatch, sale)


def on(draft):
    """(units charged for, late or not; units listed as a possible credit; the entry's duty)"""
    back = sum(Decimal(r["quantity"]) for r in draft["returns"])
    return charged(draft), back, draft["entry"]["total"]


@pytest.mark.parametrize("ids", [True, False], ids=["with-ids", "entry-before-ids-were-kept"])
def test_a_date_changed_in_xero_into_a_lodged_month_is_owed_on_the_next_entry_once(books, ids):
    """6 bottles dated 5 January. December is lodged, then the date is corrected to 20 December."""
    sync(books, date(2027, 1, 5))
    books.lodge(DECEMBER, legacy=not ids)
    sync(books, DAY)
    january = books.draft(JANUARY)
    assert on(january) == (6, 0, "119.52")
    (row,) = january["adjustments"]
    assert (row["reference"], row["date"], row["belongs_to_label"]) == ("INV-900", "2026-12-20", "December 2026")
    assert [(r["reference"], r["duty"]) for r in redated_sales(books.db, books.org.id)] == [
        ("INV-900", "118.46")
    ]  # and $1.06 levy
    books.lodge(JANUARY)
    assert on(books.draft(FEBRUARY)) == (0, 0, "0")
    assert redated_sales(books.db, books.org.id) == []


@pytest.mark.parametrize("ids", [True, False], ids=["with-ids", "entry-before-ids-were-kept"])
def test_a_date_changed_out_of_a_lodged_month_is_not_charged_again(books, ids):
    """December's entry has it. Dated January it is on no other, and put back in December it still isn't."""
    books.lodge(DECEMBER, legacy=not ids)
    for day in (date(2027, 1, 5), DAY):
        sync(books, day)
        assert [on(books.draft(m)) for m in (JANUARY, FEBRUARY)] == [(0, 0, "0")] * 2
    assert redated_sales(books.db, books.org.id) == []


def test_a_sale_only_paid_since_is_not_raised(books):
    """Its invoice changed after December was lodged, but December's entry names it."""
    books.lodge(DECEMBER)
    sync(books, date(2026, 12, 1), status="PAID")
    assert on(books.draft(JANUARY)) == (0, 0, "0")


def test_stock_sold_from_a_shop_that_is_licensed_later_is_not_charged_again(books):
    """Its duty was due when it moved to the shop. The sale only shows in December because the shop now counts."""
    shop_place = StockLocation(org_id=books.org.id, name="Shop", inside_licensed_area=False)
    books.db.add(shop_place)
    books.db.flush()
    sale = books.db.query(SalesFifoAllocation).filter_by(org_id=books.org.id).one()
    lot = books.db.get(InventoryItem, sale.inventory_item_id)
    lot.location_id = shop_place.id
    other = books.db.query(InventoryItem).filter(InventoryItem.org_id == books.org.id, InventoryItem.id != lot.id)
    move = StockTransfer(
        org_id=books.org.id,
        from_item_id=other.first().id,
        to_item_id=lot.id,
        to_location_id=shop_place.id,
        quantity=6,
        unit="bottles",
        occurred_on=date(2026, 11, 3),
        direction="out",
    )
    books.db.add(move)
    books.db.commit()
    books.lodge(DECEMBER)
    shop_place.inside_licensed_area = True
    books.db.commit()
    sync(books, date(2026, 12, 1), status="PAID")
    assert on(books.draft(JANUARY)) == (0, 0, "0")
    books.db.delete(move)
    lot.location_id = None
    books.db.flush()
    books.db.delete(shop_place)
    books.db.commit()


@pytest.mark.parametrize("seed", [*range(8), 34])
def test_a_sale_is_charged_once_whatever_dates_it_is_given(books, seed):
    """Random dates, sizes and lodgings. What was charged, less what was listed as a possible credit, is what was sold."""
    rng = random.Random(seed)
    sold, lodged, was = 6, [], [6]
    while len(lodged) < len(MONTHS):
        if rng.random() < 0.4:
            month = MONTHS[len(lodged)]
            books.lodge(month)
            lodged.append(month)
        else:
            if rng.random() < 0.25:
                sold = rng.randint(1, 12)
                was.append(sold)
            sync(books, rng.choice(MONTHS) + timedelta(days=rng.randrange(28)), sold)
    snapshots = [e.snapshot for e in books.db.query(ExciseLodgement).filter_by(org_id=books.org.id)]
    last = excise.draft(books.db, books.org.id, date(2027, 4, 1), "monthly", today=date(2027, 6, 1))
    units = sum(charged(s) for s in [*snapshots, last])
    credit = sum(Decimal(r["quantity"]) for s in [*snapshots, last] for r in s["returns"])
    assert units >= sold and units - sold <= credit <= units - min(was)
