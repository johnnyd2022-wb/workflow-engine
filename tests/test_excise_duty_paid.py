"""Bottles that came back with their duty paid owe none when they leave again; every bottle pays once
(EXCISE-RETURNED-DUTY-PAID). Sales go through the real Xero sync and batch matching, returns through Sales."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import copy
import os
import random
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.backend.event_writer import EventWriter
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.organisation import Organisation
from app.core.db.models.stock_location import StockLocation, StockTransfer
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.domain.inventory_quantity_guard import allow_inventory_quantity_write
from app.core.services import lot_holds
from app.features.compliant.models.customs_premises import CustomsCoverage, CustomsLicence
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.models.excise_credit_answer import ExciseCreditAnswer
from app.features.compliant.modules.nz_alcohol import duty_paid, excise, premises
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services import sales_returns
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from app.features.sites.service import ensure_default
from tests.factories import grant_multi_site
from tests.test_customs_premises import coverage_data, licence_data
from tests.test_excise_edited_sales import (  # noqa: F401
    DECEMBER,
    FEBRUARY,
    JANUARY,
    MARCH,
    PRODUCT,
    books,
    cleanup,
    db,
    org,
)

LATER = date(2027, 6, 1)


class Stock:
    """INV-900 sold 6 of batch 1's 20 bottles on 1 December; batch 2 has 20 more."""

    def __init__(self, books):
        self.books, self.db, self.org = books, books.db, books.org
        self.draft, self.lodge, self.edit = books.draft, books.lodge, books.edit

    def sell(self, units, day=date(2027, 1, 20), number=None):
        invoice = XeroInvoice(
            org_id=self.org.id,
            xero_invoice_id=f"inv-{uuid4()}",
            xero_tenant_id="t",
            invoice_type="ACCREC",
            status="AUTHORISED",
            invoice_number=number or f"INV-{uuid4().hex[:6]}",
            date=day,
        )
        self.db.add(invoice)
        self.db.flush()
        self.db.add(
            XeroInvoiceLineItem(
                org_id=self.org.id,
                invoice_id=invoice.id,
                xero_line_item_id="line",
                description="Dry gin",
                quantity=units,
                unit_amount=10,
                line_amount=10 * units,
            )
        )
        self.db.flush()
        SalesTraceabilityService(self.db).reconcile_org(self.org.id)
        self.db.commit()
        return invoice

    def void(self, invoice):
        invoice.status = "VOIDED"
        self.db.flush()
        SalesTraceabilityService(self.db).reconcile_org(self.org.id)
        self.db.commit()

    def sale(self, invoice=None):
        number = invoice.xero_invoice_id if invoice is not None else "xi-void-after-return"
        return (
            self.db.query(SalesFifoAllocation)
            .filter_by(org_id=self.org.id, xero_invoice_id=number)
            .order_by(SalesFifoAllocation.quantity.desc())
            .first()
        )

    def back(self, units, sale=None, condition="resaleable", on=date(2026, 12, 2), **more):
        source = {"allocation_id": (sale or self.sale()).id} if not more else more
        ret = sales_returns.record_return(
            self.db, self.org.id, None, condition=condition, quantity=units, received_on=on, **source
        )
        self.db.commit()
        return ret

    def batch(self, number=1):
        return next(
            i
            for i in self.db.query(InventoryItem).filter_by(org_id=self.org.id).order_by(InventoryItem.created_at)
            if (i.extra_data or {}).get("batch_number") == number
        )

    def answer(self, record, claimed):
        duty_paid.answer(self.db, self.org.id, record, claimed, None)
        self.db.commit()

    def place(self, name, licensed):
        place = StockLocation(org_id=self.org.id, name=name, inside_licensed_area=licensed)
        self.db.add(place)
        self.db.commit()
        return place

    def move(self, lot, units, to, on=date(2027, 1, 10)):
        moved, _ = InventoryRepository(self.db).move_lot(self.org.id, lot.id, str(units), to and to.id, on)
        return moved


def charged(draft):
    """Bottles this entry charges for: its own, and late ones."""
    own = sum((Decimal(line["units"]) for line in draft["lines"]), Decimal(0))
    return own + sum((Decimal(a["quantity"]) for a in draft["adjustments"]), Decimal(0))


def free(draft):
    return sum((Decimal(row["quantity"]) for row in draft["duty_paid"]), Decimal(0))


@pytest.fixture
def stock(books, monkeypatch):
    # These books run into 2027, and a return can't be dated in the future: move only that limit.
    monkeypatch.setattr(sales_returns, "timedelta", lambda days: timedelta(days=days + 365))
    yield Stock(books)
    db, org_id = books.db, books.org.id
    db.rollback()
    db.query(ExciseCreditAnswer).filter_by(org_id=org_id).delete()
    db.query(StockTransfer).filter_by(org_id=org_id).delete()
    for lot in db.query(InventoryItem).filter_by(org_id=org_id):
        lot.location_id, lot.supplier_batch_number = None, None
    db.flush()
    db.query(StockLocation).filter_by(org_id=org_id).delete()
    db.commit()


def test_returned_bottles_owe_nothing_when_sold_again_and_the_entry_says_why(stock):
    stock.lodge(DECEMBER)
    stock.back(2)
    stock.sell(5, number="INV-AGAIN")
    january = stock.draft(JANUARY)
    # 5 sold, 2 of them already paid for in December: 3 x 0.7 L x 44% = 0.924 LAL, at $64.10.
    (line,) = january["entry"]["lines"]
    assert (line["units"], line["statistical_lal"], line["duty"]) == ("3", "0.924", "59.23")
    assert (january["total_lal"], january["entry"]["total_duty"]) == ("0.924", "59.23")
    (row,) = january["duty_paid"]
    assert (row["reference"], row["quantity"], row["lal"]) == ("INV-AGAIN", "2", "0.616")
    assert (row["credit"]["reference"], row["credit"]["date"]) == ("INV-900", "2026-12-02")
    (credit,) = january["returns"]
    assert (credit["quantity"], credit["duty"], credit["belongs_to_label"]) == ("2", "paid", "December 2026")

    stock.lodge(JANUARY)
    lodged = copy.deepcopy(stock.draft(JANUARY))
    stock.sell(4, day=date(2027, 2, 3))
    february = stock.draft(FEBRUARY)
    assert (charged(february), free(february), february["returns"]) == (4, 0, [])  # the two are used up
    assert stock.draft(JANUARY)["duty_paid"] == lodged["duty_paid"] and lodged["total_lal"] == "0.924"


def test_a_return_and_resale_before_anything_is_lodged_pays_once(stock):
    stock.back(2)
    stock.sell(2, day=date(2026, 12, 9))
    december = stock.draft(DECEMBER)
    assert (charged(december), free(december)) == (6, 2)  # 8 sold, 2 of them twice


def test_bottles_from_a_sale_voided_before_it_was_declared_still_owe_duty(stock):
    stock.back(2)
    stock.edit(6, "VOIDED")
    stock.sell(2, day=date(2026, 12, 9))
    december = stock.draft(DECEMBER)
    assert (charged(december), free(december)) == (2, 0)
    assert [r["duty"] for r in december["returns"]] == ["unpaid"]
    with pytest.raises(duty_paid.CreditNotFoundError):  # there is no duty to have claimed
        stock.answer(december["returns"][0]["record"], False)


def test_bottles_from_a_declared_sale_since_voided_owe_nothing(stock):
    stock.lodge(DECEMBER)
    stock.back(2)
    stock.edit(6, "VOIDED")  # the other 4 go back too
    stock.sell(7)
    january = stock.draft(JANUARY)
    assert (charged(january), free(january)) == (1, 6)
    assert sorted((r.get("kind"), r["quantity"], r["duty"]) for r in january["returns"] if r.get("kind")) == [
        ("sale_reduced", "4", "paid")
    ]


def test_a_cut_sale_that_goes_back_up_owes_nothing_unless_its_bottles_went_elsewhere(stock):
    stock.lodge(DECEMBER)
    stock.edit(4)
    stock.sell(2)
    assert (charged(stock.draft(JANUARY)), free(stock.draft(JANUARY))) == (0, 2)
    stock.edit(6)  # not lodged yet: the first sale takes its bottles back, so the other owes
    assert (charged(stock.draft(JANUARY)), free(stock.draft(JANUARY))) == (2, 0)
    stock.edit(4)  # cut again, after that other sale had left
    assert (charged(stock.draft(JANUARY)), free(stock.draft(JANUARY))) == (2, 0)
    stock.sell(2, day=date(2027, 1, 25))
    assert (charged(stock.draft(JANUARY)), free(stock.draft(JANUARY))) == (2, 2)
    stock.lodge(JANUARY)
    stock.edit(6)  # lodged: the last sale used them, so these two owe
    (owed,) = stock.draft(FEBRUARY)["adjustments"]
    assert (owed["reference"], owed["quantity"]) == ("INV-900", "2")
    stock.lodge(FEBRUARY)
    assert charged(stock.draft(MARCH)) == 0


def test_a_sale_cut_twice_is_listed_twice_and_each_part_is_asked_about(stock):
    stock.lodge(DECEMBER)
    stock.edit(4)
    stock.lodge(JANUARY)
    stock.edit(3)
    (more,) = stock.draft(FEBRUARY)["returns"]
    assert (more["quantity"], more["declared"]) == ("1", "6")
    (first,) = stock.draft(JANUARY)["returns"]
    assert first["quantity"] == "2" and first["record"] != more["record"]
    stock.answer(first["record"], True)
    stock.sell(3, day=date(2027, 2, 3))
    assert (charged(stock.draft(FEBRUARY)), free(stock.draft(FEBRUARY))) == (2, 1)


def test_a_claimed_credit_owes_duty_again_and_the_answer_can_change(stock):
    stock.lodge(DECEMBER)
    ret = stock.back(2)
    stock.sell(2)
    record = f"return:{ret.id}"
    for claimed, expected in ((True, (2, 0)), (False, (0, 2)), (True, (2, 0))):
        stock.answer(record, claimed)
        january = stock.draft(JANUARY)
        assert (charged(january), free(january)) == expected
        assert january["returns"][0]["duty"] == ("claimed" if claimed else "paid")
    assert stock.db.query(ExciseCreditAnswer).filter_by(org_id=stock.org.id).count() == 3  # all three kept


@pytest.mark.parametrize("cut", [False, True], ids=["returned", "sale-cut"])
def test_an_answer_changed_after_lodging_is_owed_on_the_next_entry_once(stock, cut):
    stock.lodge(DECEMBER)
    if cut:
        stock.edit(4)
    else:
        stock.back(2)
    stock.sell(3, number="INV-AGAIN")
    stock.lodge(JANUARY)
    before = copy.deepcopy(
        stock.db.query(ExciseLodgement).filter_by(period_start=JANUARY, org_id=stock.org.id).one().snapshot
    )
    record = stock.draft(JANUARY)["returns"][0]["record"]
    assert (charged(stock.draft(JANUARY)), charged(stock.draft(FEBRUARY))) == (1, 0)
    stock.answer(record, True)
    (owed,) = stock.draft(FEBRUARY)["adjustments"]
    assert (owed["reference"], owed["quantity"], owed["belongs_to_label"]) == ("INV-AGAIN", "2", "January 2027")
    assert stock.draft(JANUARY)["returns"][0]["duty"] == "claimed"  # the page shows today's answer
    stock.lodge(FEBRUARY)
    assert charged(stock.draft(MARCH)) == 0
    # Back to "not claimed" once charged: those bottles are sold, so nothing in stock becomes duty paid.
    stock.answer(record, False)
    stock.sell(2, day=date(2027, 3, 3))
    assert (charged(stock.draft(MARCH)), free(stock.draft(MARCH))) == (2, 0)
    stock.db.expire_all()
    assert stock.db.query(ExciseLodgement).filter_by(period_start=JANUARY, org_id=stock.org.id).one().snapshot == before


def test_an_answer_changed_after_lodging_reaches_stock_that_was_moved_out(stock):
    stock.lodge(DECEMBER)
    ret = stock.back(2)
    stock.move(stock.batch(), 3, stock.place("Shop", False))
    january = stock.draft(JANUARY)
    assert (charged(january), free(january), january["duty_paid"][0]["kind"]) == (1, 2, "moved_out")
    stock.lodge(JANUARY)
    assert charged(stock.draft(FEBRUARY)) == 0
    stock.answer(f"return:{ret.id}", True)
    assert [a["quantity"] for a in stock.draft(FEBRUARY)["adjustments"]] == ["2"]
    stock.lodge(FEBRUARY)
    assert charged(stock.draft(MARCH)) == 0


@pytest.mark.parametrize("resold", ["returned", "cut"])
def test_bottles_are_only_as_paid_as_the_sale_they_came_back_from(stock, resold):
    """Return, resale, back again, voided, resold: refund the first credit and nobody has paid for them."""
    stock.lodge(DECEMBER)
    first = stock.back(2)
    middle = stock.sell(2, day=date(2027, 1, 5), number="INV-MIDDLE")
    stock.lodge(JANUARY)
    if resold == "returned":
        stock.back(2, stock.sale(middle), on=date(2027, 2, 2))
    stock.void(middle)
    stock.sell(2, day=date(2027, 2, 20), number="INV-LAST")
    assert (charged(stock.draft(FEBRUARY)), free(stock.draft(FEBRUARY))) == (0, 2)
    stock.lodge(FEBRUARY)
    stock.answer(f"return:{first.id}", True)
    (owed,) = stock.draft(MARCH)["adjustments"]
    assert (owed["reference"], owed["quantity"]) == ("INV-LAST", "2")


def test_a_late_removal_partly_paid_is_carried_once(stock):
    ret = stock.back(2)
    stock.lodge(DECEMBER)
    stock.move(stock.batch(), 5, stock.place("Shop", False), on=date(2026, 12, 20))
    january = stock.draft(JANUARY)
    assert (charged(january), free(january)) == (3, 2)
    stock.lodge(JANUARY)
    assert (charged(stock.draft(FEBRUARY)), free(stock.draft(FEBRUARY))) == (0, 0)
    stock.answer(f"return:{ret.id}", True)
    assert charged(stock.draft(FEBRUARY)) == 2
    stock.lodge(FEBRUARY)
    assert charged(stock.draft(MARCH)) == 0


def test_a_sale_dated_before_the_bottles_came_back_owes_duty(stock):
    stock.lodge(DECEMBER)
    stock.back(2, on=date(2027, 1, 15))
    stock.sell(2, day=date(2027, 1, 10))
    stock.sell(2, day=date(2027, 1, 20))
    january = stock.draft(JANUARY)
    assert (charged(january), free(january)) == (2, 2)


def test_bottles_returned_again_stay_paid(stock):
    stock.lodge(DECEMBER)
    stock.back(2)
    again = stock.sell(2, day=date(2027, 1, 5))
    stock.back(2, stock.sale(again), on=date(2027, 1, 8))
    stock.sell(2, day=date(2027, 1, 20))
    january = stock.draft(JANUARY)
    assert (charged(january), free(january)) == (0, 4)


def test_destroyed_bottles_are_no_credit_and_damaged_ones_are_once_released(stock):
    stock.lodge(DECEMBER)
    stock.back(1, condition="destroyed")
    damaged = stock.back(2, condition="damaged")
    stock.sell(14)  # everything left in batch 1
    january = stock.draft(JANUARY)
    assert (charged(january), free(january), len(january["returns"])) == (14, 0, 1)
    lot_holds.release_hold(stock.db, stock.org.id, damaged.hold_id, "Labels replaced", None)
    stock.db.commit()
    stock.sell(22, day=date(2027, 1, 25))  # batch 2's 20, and the two released
    january = stock.draft(JANUARY)
    assert (charged(january), free(january)) == (34, 2)


def _waste(stock, lot, units):
    sales_returns._write_off(stock.db, stock.org.id, lot, Decimal(units), "Broken", None)
    stock.db.commit()


def _use_in_a_batch(stock, lot, units):
    with allow_inventory_quantity_write("execution_step_inventory"):
        lot.quantity -= units
        stock.db.flush()
    EventWriter(stock.db, stock.org.id).emit(
        event_type="inventory_item.consumed",
        entity_type="inventory_item",
        entity_id=lot.id,
        payload={"quantity_consumed": str(units), "unit": lot.unit},
    )
    stock.db.commit()


@pytest.mark.parametrize("lose", [_waste, _use_in_a_batch])
def test_lost_or_used_bottles_are_the_unpaid_ones_first_and_paid_never_outnumber_what_is_left(stock, lose):
    stock.lodge(DECEMBER)
    undeclared = stock.sell(4)  # batch 1: 10 left
    stock.back(3)  # 13, of which 3 are paid
    lose(stock, stock.batch(), 11)  # 2 left, both paid
    stock.void(undeclared)  # 4 unpaid ones go back: 6
    stock.sell(6)
    january = stock.draft(JANUARY)
    assert (charged(january), free(january)) == (4, 2)


def test_paid_bottles_move_first_within_the_licensed_area(stock):
    stock.lodge(DECEMBER)
    stock.back(2)
    moved = stock.move(stock.batch(), 5, stock.place("Upstairs", True))
    invoice = stock.sell(14)  # what stayed in batch 1 (11) and 3 of the moved, whichever lot matching takes first
    lots = {
        a.inventory_item_id: a.quantity
        for a in stock.db.query(SalesFifoAllocation).filter_by(
            org_id=stock.org.id, xero_invoice_id=invoice.xero_invoice_id
        )
    }
    january = stock.draft(JANUARY)
    assert free(january) == min(2, lots.get(moved.id, 0)) and charged(january) + free(january) == 14
    assert lots.get(moved.id, 0) >= 2


def test_stock_brought_back_from_the_shop_owes_nothing_the_second_time(stock):
    stock.batch().supplier_batch_number = "B1"  # so what comes back joins its batch again
    shop = stock.place("Shop", False)
    out = stock.move(stock.batch(), 4, shop, on=date(2026, 12, 5))
    stock.lodge(DECEMBER)
    stock.move(out, 3, None, on=date(2027, 1, 5))
    stock.sell(3)
    january = stock.draft(JANUARY)
    assert (charged(january), free(january)) == (0, 3) and january["returns"][0]["duty"] == "paid"


def test_an_invoice_edited_before_lodging_gives_back_the_paid_bottles_it_took(stock):
    """Xero edits put a sale's bottles back and take them again: they are the same bottles, not unpaid ones."""
    stock.lodge(DECEMBER)
    stock.back(2)
    sale = stock.sell(14)  # batch 1's last 14 and none of batch 2, so the two are among them
    stock.void(sale)
    stock.sell(3)
    january = stock.draft(JANUARY)
    assert (charged(january), free(january)) == (1, 2)


def test_a_declared_sale_that_grows_uses_paid_bottles_when_the_batch_holds_no_others(stock):
    """Its extra bottles are dated before the others came back, but there is nothing else they can have been."""
    whole = stock.sell(14, day=date(2026, 12, 5))  # batch 1 is empty
    stock.lodge(DECEMBER)
    stock.back(3, stock.sale(whole), on=date(2027, 1, 4))
    stock.edit(9)  # INV-900, sold on 1 December, takes those three
    assert stock.batch().quantity == 0
    january = stock.draft(JANUARY)
    assert (charged(january), free(january)) == (0, 3)


def test_a_cut_sale_that_grows_again_on_paid_bottles_clears_those_sold_in_between(stock):
    """INV-900 is cut by 3 and another sale takes those 3. INV-GONE's 5 come back, and INV-900 takes 3 of them. Both
    lots of duty were paid, so the sale in between owes none, and only 2 paid bottles are left."""
    gone = stock.sell(5, day=date(2026, 12, 6), number="INV-GONE")
    stock.lodge(DECEMBER)
    stock.edit(3)
    stock.sell(3, day=date(2027, 1, 12), number="INV-BETWEEN")
    stock.void(gone)
    stock.edit(6)
    january = stock.draft(JANUARY)
    assert (charged(january), free(january)) == (0, 3)
    (row,) = january["duty_paid"]
    assert (row["reference"], row["credit"]["reference"]) == ("INV-BETWEEN", "INV-900")
    stock.sell(4, day=date(2027, 1, 25))
    january = stock.draft(JANUARY)
    assert (charged(january), free(january)) == (2, 5)
    stock.lodge(JANUARY)
    assert (charged(stock.draft(FEBRUARY)), free(stock.draft(FEBRUARY))) == (0, 0)


def test_a_declared_sale_moved_onto_paid_bottles_of_another_batch_leaves_its_own_paid(stock):
    """INV-900's 9 are declared as 6 of batch 1 and 3 of batch 2. INV-GONE's 14 come back to batch 1, and an edit then
    takes all 8 INV-900 still needs from there: 2 of them INV-GONE's. The 3 it put back in batch 2 are paid: 1 as the
    cut, and 2 in place of those. All 40 bottles pay once: 23 in December, 17 now."""
    gone = stock.sell(14, day=date(2026, 12, 5), number="INV-GONE")  # batch 1 is empty
    stock.edit(9)
    stock.lodge(DECEMBER)
    assert charged(stock.draft(DECEMBER)) == 23
    stock.void(gone)
    stock.edit(8)
    assert (stock.batch(1).quantity, stock.batch(2).quantity) == (12, 20)
    stock.sell(32)
    january = stock.draft(JANUARY)
    assert (charged(january), free(january)) == (17, 15)
    stock.lodge(JANUARY)
    assert (charged(stock.draft(FEBRUARY)), free(stock.draft(FEBRUARY))) == (0, 0)


def test_goods_with_no_sale_on_record_owe_duty_until_someone_says_it_was_paid(stock):
    ret = stock.back(2, product_name=PRODUCT, unit="bottles")
    assert ret.allocation_id is None
    (row,) = stock.draft(DECEMBER)["returns"]
    assert row["duty"] == "unknown"
    lot = stock.db.get(InventoryItem, ret.resulting_lot_id)
    lot.source_output_id = stock.batch().source_output_id
    stock.db.commit()
    stock.sell(36)  # both batches and the two
    assert (charged(stock.draft(JANUARY)), free(stock.draft(JANUARY))) == (36, 0)
    stock.answer(row["record"], False)
    assert (charged(stock.draft(JANUARY)), free(stock.draft(JANUARY))) == (34, 2)


def test_an_entry_lodged_before_this_rule_leaves_the_credit_to_the_next_sale(stock, monkeypatch):
    """January charged the resold bottles again. Their credit is still unused, so later ones from the batch use it,
    but only while the batch holds that many."""
    stock.lodge(DECEMBER)
    stock.back(2)
    stock.sell(5)
    with monkeypatch.context() as before:
        before.setattr(duty_paid.DutyPaid, "split", lambda self, removals, *a, **k: (removals, []))
        stock.lodge(JANUARY)
    assert (charged(stock.draft(JANUARY)), free(stock.draft(JANUARY))) == (5, 0)
    stock.sell(4, day=date(2027, 2, 3))
    assert (charged(stock.draft(FEBRUARY)), free(stock.draft(FEBRUARY))) == (2, 2)


def test_the_years_duty_leaves_paid_bottles_out(stock):
    stock.lodge(DECEMBER)
    stock.back(2)
    stock.sell(5)
    stock.sell(1, day=date(2027, 3, 4))
    year = excise.position(stock.db, stock.org.id, None, today=LATER)["year"]
    entries = [stock.draft(date(2027, month, 1))["entry"]["total_duty"] for month in (1, 2, 3, 4, 5)]
    assert Decimal(year["estimated_duty"]) == sum(map(Decimal, entries)) == Decimal("59.23") + Decimal("19.74")


def _claim_some(stock, rng, months, chance):
    for month in months:
        for record in [row["record"] for row in stock.draft(month)["returns"]]:
            now = {row["record"]: row["duty"] for row in stock.draft(month)["returns"]}
            if rng.random() < chance and now[record] == "paid":
                stock.answer(record, True)


def _random_history(stock, seed, plain=True, crowded=False):
    """Sales, edits, voids, returns and lodging in a random order; then everything left is sold and lodged. All 40
    bottles have gone, so 40 were charged for, plus one more for each whose duty Customs gave back.

    ``plain``: no edit after a return, and claims only at the end. ``crowded``: batch 1 starts nearly empty and most
    steps edit or void, so sales keep moving between the two batches."""
    rng = random.Random(seed)
    months = [DECEMBER, JANUARY, FEBRUARY, MARCH]
    choices = ["sell", "sell", "edit", "return", "return", "void"]
    sales = []
    if crowded:
        choices = ["sell", "edit", "edit", "return", "void"]
        sales.append(stock.sell(rng.randint(9, 14), day=date(2026, 12, 2)))
    for number, month in enumerate(months):
        for step in range(5):
            day = month.replace(day=3 + 5 * step)
            what = rng.choice(choices)
            if what == "sell":
                sales.append(stock.sell(rng.randint(1, 5), day=day))
            elif what == "edit":
                sent_back = stock.db.query(sales_returns.SalesReturn).filter_by(org_id=stock.org.id).count()
                if not (plain and sent_back):
                    stock.edit(rng.randint(1, 12 if crowded else 9))
            elif what == "return":
                sale = stock.sale(rng.choice(sales)) if sales else stock.sale()
                left = sale and int(
                    sale.quantity - sales_returns._returned_on_allocation(stock.db, stock.org.id, sale.id)
                )
                if left:
                    stock.back(rng.randint(1, left), sale, on=day)
            elif what == "void" and sales:
                stock.void(sales.pop(rng.randrange(len(sales))))
        if number < 3:
            stock.lodge(month)
        if not plain:
            _claim_some(stock, rng, months[:number], 0.15)
    left = sum(i.quantity for i in stock.db.query(InventoryItem).filter_by(org_id=stock.org.id))
    if left:
        stock.sell(int(left), day=date(2027, 4, 9))
    _claim_some(stock, rng, months[:3], 0.3)
    # A chain of sales and returns of the same bottles paid once, so it can be refunded once.
    refunded = sum(
        Decimal(row.get("duty_was_paid_on", row["quantity"]))
        for month in months[:3]
        for row in stock.draft(month)["returns"]
        if row["duty"] == "claimed"
    )
    for month in (MARCH, date(2027, 4, 1)):
        stock.lodge(month)
    total = sum(charged(stock.draft(m)) for m in (*months, date(2027, 4, 1)))
    after = charged(stock.draft(date(2027, 5, 1)))
    assert (total, after) == (40 + refunded, 0)


@pytest.mark.parametrize("seed", range(40))
def test_every_bottle_pays_exactly_once_whatever_happens(stock, seed):
    _random_history(stock, seed)


@pytest.mark.parametrize("seed", [1282, 5002, 5034, 5036, 5069, 5086, 5091, 5108, 5183, 5210, 5236])
def test_every_bottle_pays_once_when_a_sale_moves_between_batches(stock, seed):
    """Histories the ledger, or a first attempt at this rule, once charged 1 to 5 bottles too many for."""
    _random_history(stock, seed, plain=False, crowded=seed >= 5000)


# --- switching between one site and several (EXCISE-SITE-SWITCH-LODGED-AGAIN) -----------------------


@pytest.fixture
def switching(stock, monkeypatch):
    """These books, with several sites switched on and off between lodgings. Every
    month reads and lodges as all of its entries together."""
    db, org_id = stock.db, stock.org.id
    main = ensure_default(db, org_id)
    grant_multi_site(db, org_id)

    def turn(on):
        db.query(Organisation).filter_by(id=org_id).update({"multiple_sites_enabled": on})
        if on:
            db.query(InventoryItem).filter_by(org_id=org_id, site_id=None).update({"site_id": main.id})
        db.commit()
        db.expire_all()

    def entries(month):
        found = {}
        for draft in excise.entries(db, org_id, month, "monthly", today=LATER):
            shared = draft["status"] == "lodged" and draft["whole_business"]
            found[None if shared else (draft["cca"] or {}).get("id")] = draft
        return list(found.values())

    def draft(month):
        return {
            key: [row for entry in entries(month) for row in entry[key]]
            for key in ("lines", "adjustments", "returns", "duty_paid")
        }

    def lodge(month):
        for entry in entries(month):
            if entry["status"] != "lodged":
                licence = entry["cca"] and entry["cca"]["id"]
                excise.lodge(db, org_id, month, "monthly", LATER, None, None, today=LATER, licence_id=licence)
                db.commit()
        if stock.turns:
            turn(stock.turns.pop(0))

    def licences(since):
        first = premises.add_licence(db, org_id, licence_data(number="CCA-1", valid_from=since))
        premises.add_coverage(db, org_id, coverage_data(first, main, valid_from=since))
        premises.add_licence(db, org_id, licence_data(number="CCA-2", kind="oss", valid_from=since))
        db.commit()

    stock.draft, stock.lodge, stock.turn, stock.licences = draft, lodge, turn, licences
    yield stock
    db.rollback()
    for model in (ExciseLodgement, CustomsCoverage, CustomsLicence):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    db.commit()


def test_bottles_from_a_sale_on_both_kinds_of_entry_owe_nothing_when_sold_again(switching):
    """INV-900: 6 on December's one-site entry, then 4 more on CCA-1's January one. Cut back to 6, those 4 are paid."""
    switching.licences("2026-01-01")
    switching.turns = [True]
    switching.lodge(DECEMBER)
    switching.edit(10)
    invoice = switching.db.query(XeroInvoice).filter_by(org_id=switching.org.id, invoice_number="INV-900").one()
    invoice.date = date(2027, 1, 5)
    switching.db.commit()
    assert charged(switching.draft(JANUARY)) == 4
    switching.lodge(JANUARY)
    switching.edit(6)
    invoice.date = date(2027, 1, 5)
    switching.db.commit()
    assert [r["quantity"] for r in switching.draft(FEBRUARY)["returns"]] == ["4"]
    switching.lodge(FEBRUARY)
    switching.sell(5, date(2027, 3, 20))
    march = switching.draft(MARCH)
    assert (charged(march), free(march), march["returns"]) == (1, 4, [])


@pytest.mark.parametrize("plain", [True, False], ids=["plain", "edits"])
@pytest.mark.parametrize("seed", range(int(os.getenv("SWITCH_SEEDS", "3"))))
def test_every_bottle_pays_once_whenever_the_sites_are_switched(switching, seed, plain):
    rng = random.Random(1000 + seed)
    starts_on = rng.random() < 0.5
    turns, on = [], starts_on
    for _ in range(5):
        on = on if rng.random() < 0.3 else not on
        turns.append(on)
    # Registered from the start, or only once several sites were first switched on, when that came later.
    first_on = 0 if starts_on else turns.index(True) + 1 if True in turns else 0
    since = "2026-01-01" if rng.random() < 0.5 else excise._months_after(DECEMBER, first_on).isoformat()
    switching.licences(since)
    switching.turns = turns
    if starts_on:
        switching.turn(True)
    _random_history(switching, seed, plain=plain)
