"""Sales on entries lodged before 24 December 2026, which name them by invoice number alone. A number can be changed in
Xero, so it is never proof: what can't be told is listed to check, and never charged for on a guess
(EXCISE-REDATED-SALE-LOST)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import copy
import os
import random
from collections import defaultdict
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm.attributes import flag_modified

from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.modules.nz_alcohol import excise
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from scripts.excise_redated_sales import redated_sales
from tests.test_compliant_routes import flask_app  # noqa: F401 -- shared fixture
from tests.test_excise import world  # noqa: F401 -- shared fixture
from tests.test_excise_duty_paid import charged

JUL, AUG, SEP, OCT = (date(2026, month, 1) for month in (7, 8, 9, 10))
NOV, LATER = date(2026, 11, 1), date(2027, 1, 10)
HISTORIES = int(os.environ.get("EXCISE_HISTORIES", "30"))
# What a row has kept, by when its entry was lodged: the two shapes on real entries, then the least there could be.
LOT, BATCH, NUMBER = "names its lot", "names its batch", "names only the invoice"
SHAPES = pytest.mark.parametrize("shape", [LOT, BATCH])


def make_old(entry, shape):
    snapshot = copy.deepcopy(entry.snapshot)
    for line in snapshot["lines"]:
        for row in line["removals"]:
            for key in ("record", "invoice_id", *(("item_id",) if shape != LOT else ())):
                row.pop(key, None)
            if shape == NUMBER:
                row.pop("batch")
        if shape != LOT:
            line.pop("output_id", None)
        if shape == NUMBER:
            line.pop("product")
    entry.snapshot = snapshot
    flag_modified(entry, "snapshot")


class Books:
    def __init__(self, world):
        self.world, self.db, self.org_id = world, world["db"], world["org"].id
        self.lot = world["lot"]("VAT44", 500)

    def sell(self, units, day, number, lot=None):
        return self.world["sell"](lot or self.lot, str(units), day, number)

    def draft(self, month):
        return excise.draft(self.db, self.org_id, month, "monthly", today=LATER)

    def lodge(self, month, shape=None):
        entry = excise.lodge(self.db, self.org_id, month, "monthly", LATER, None, None, today=LATER)
        self.db.flush()
        said = copy.deepcopy(entry.snapshot)
        if shape:
            make_old(entry, shape)
        self.db.commit()
        return said

    def change(self, invoice, number=None, day=None, units=None, lots=None):
        """As the Xero sync does. New units put the stock back and take it again, in new records: one for each of
        ``lots``, the units shared between them."""
        invoice.invoice_number, invoice.date = number or invoice.invoice_number, day or invoice.date
        if units is not None:
            mine = {"org_id": self.org_id, "xero_invoice_id": invoice.xero_invoice_id}
            self.db.query(SalesFifoAllocation).filter_by(**mine).delete()
            invoice.status = "AUTHORISED" if units else "VOIDED"
            lots = (lots or [self.lot])[: units or None]
            for line, lot in enumerate(lots if units else []):
                self.db.add(
                    SalesFifoAllocation(
                        **mine,
                        xero_line_key=f"l{line + 1}",
                        inventory_item_id=lot.id,
                        product_name=lot.name,
                        quantity=units // len(lots) + (units % len(lots) if line == 0 else 0),
                        unit=lot.unit,
                    )
                )
        self.db.commit()

    def says(self, month):
        """(units charged for, [(sale to check, its units, its duty)]) on the entry for ``month``."""
        draft = self.draft(month)
        return charged(draft), [(r["reference"], r["quantity"], r["duty"]) for r in draft["to_check"]]


@pytest.fixture
def books(world):
    made = Books(world)
    yield made
    made.db.rollback()
    made.db.query(ExciseLodgement).filter_by(org_id=made.org_id).delete()
    made.db.commit()


@SHAPES
def test_a_renumbered_sale_is_the_one_on_the_old_entry(books, shape):
    """Codex's case: only the number changed. It was charged for again."""
    sale = books.sell(6, JUL, "INV-900")
    books.sell(4, JUL, "INV-800")
    books.lodge(JUL, shape)
    books.change(sale, "INV-901")
    assert books.says(AUG) == (0, [])
    assert redated_sales(books.db, books.org_id) == []


@SHAPES
def test_a_sale_renumbered_and_redated_is_only_listed_to_check(books, shape):
    sale = books.sell(6, JUL, "INV-900")
    books.lodge(JUL, shape)
    books.lodge(AUG, shape)
    for day in (date(2026, 7, 20), date(2026, 8, 20), date(2026, 9, 20)):  # in July still, a lodged month, an open one
        books.change(sale, "INV-901", day)
        assert books.says(SEP) == (0, [("INV-901", "6", "118.46")]), day
        assert books.draft(SEP)["to_check"][0]["belongs_to_label"] == "July 2026"
    # Still said on the next entry, and in what September was lodged with.
    assert books.lodge(SEP)["to_check"][0]["reference"] == "INV-901"
    assert books.says(OCT) == (0, [("INV-901", "6", "118.46")])
    # Its own number again: the entry has it.
    books.change(sale, "INV-900")
    assert books.says(OCT) == (0, [])


@SHAPES
def test_a_sale_renumbered_and_resized_is_only_listed_to_check(books, shape):
    sale = books.sell(6, JUL, "INV-900")
    books.lodge(JUL, shape)
    books.change(sale, "INV-901", units=9)
    assert books.says(AUG) == (0, [("INV-901", "9", "177.69")])


@SHAPES
def test_two_invoices_that_swapped_numbers_owe_nothing(books, shape):
    one, two = books.sell(6, JUL, "INV-1"), books.sell(4, JUL, "INV-2")
    books.lodge(JUL, shape)
    books.change(one, "INV-2")
    books.change(two, "INV-1")
    assert books.says(AUG) == (0, []) and books.draft(AUG)["returns"] == []


@SHAPES
def test_the_same_lot_sold_twice_on_one_day(books, shape):
    """Two sales alike. Either renumbered, or both, or both swapped: neither is owed. A third one redated in can't be
    told from them."""
    one, two = books.sell(6, JUL, "INV-1"), books.sell(6, JUL, "INV-2")
    third = books.sell(6, date(2026, 10, 5), "INV-3")
    books.lodge(JUL, shape)
    for first, second in (("INV-8", "INV-2"), ("INV-8", "INV-9"), ("INV-2", "INV-1")):
        books.change(one, first)
        books.change(two, second)
        assert books.says(AUG) == (0, []), (first, second)
    books.change(one, "INV-8")
    books.change(third, day=JUL)
    owed, check = books.says(AUG)
    assert owed == 0 and {c[0] for c in check} == {"INV-3", "INV-8"}


def test_an_entry_with_nothing_but_a_number(books):
    """With its number the sale is the one on the entry. With another, nothing says which it is."""
    sale = books.sell(6, JUL, "INV-900")
    books.lodge(JUL, NUMBER)
    books.change(sale, day=date(2026, 7, 9))
    assert books.says(AUG) == (0, [])
    books.change(sale, "INV-901")
    assert books.says(AUG) == (0, [("INV-901", "6", "118.46")])


@pytest.mark.parametrize("shape", [LOT, BATCH, NUMBER])
def test_a_sale_that_is_not_on_the_old_entry_is_still_charged_for(books, shape):
    """Every row on it is another invoice, so this one, dated into July since, was never declared."""
    books.sell(4, JUL, "INV-800")
    sale = books.sell(6, date(2026, 10, 5), "INV-900")
    books.lodge(JUL, shape)
    books.change(sale, day=date(2026, 7, 9))
    assert books.says(AUG) == (6, [])
    assert [r["duty"] for r in redated_sales(books.db, books.org_id)] == ["118.46"]
    books.lodge(AUG)
    assert books.says(SEP) == (0, [])


def test_a_new_sale_in_its_own_month_is_charged_for_beside_a_renumbered_one(books):
    sale = books.sell(6, JUL, "INV-900")
    books.sell(6, AUG, "INV-901")
    books.lodge(JUL, LOT)
    books.change(sale, "INV-950", date(2026, 7, 20))
    assert books.says(AUG) == (6, [("INV-950", "6", "118.46")])


@SHAPES
def test_a_sale_on_an_old_entry_dated_into_an_open_month_is_not_charged_there(books, shape):
    """Its number is the same. An entry that names only the batch still says which stock it was."""
    sale = books.sell(6, JUL, "INV-900")
    books.lodge(JUL, shape)
    books.change(sale, day=date(2026, 8, 20))
    assert books.says(AUG) == (0, [])
    books.change(sale, units=8)
    assert books.says(AUG) == (2, [])


@SHAPES
@pytest.mark.parametrize("both_old", [False, True], ids=["then-by-id", "both-old"])
def test_a_sale_another_entry_has_is_never_matched_to_a_renumbered_one(books, shape, both_old):
    """Codex on !1074: six of each, one in July and one in August. The July one gets a new number and date, and the
    August one is given the July one's old date. Neither changed size, so nothing is owed and nothing came back."""
    first, other = books.sell(6, JUL, "INV-900"), books.sell(6, AUG, "INV-800")
    books.lodge(JUL, shape)
    books.lodge(AUG, shape if both_old else None)
    books.change(first, "INV-901", date(2026, 7, 12))
    books.change(other, day=JUL)
    draft = books.draft(SEP)
    assert (charged(draft), draft["returns"]) == (0, [])
    # The one with the new number can't be told from a sale that was never declared, so somebody is asked.
    assert [row["reference"] for row in draft["to_check"]] == ["INV-901"]


@SHAPES
def test_a_sale_raised_then_cut_after_an_old_entry_is_a_credit_not_a_question(books, shape):
    """August says it carried 3 more of the 6 July had, so July's row is that sale however few are left of it."""
    sale = books.sell(6, JUL, "INV-900")
    books.lodge(JUL, shape)
    books.change(sale, units=9)
    assert charged(books.lodge(AUG)) == 3
    books.change(sale, units=4)
    draft = books.draft(SEP)
    assert (charged(draft), draft["to_check"]) == (0, [])
    assert [row["quantity"] for row in draft["returns"]] == ["5"]


@pytest.mark.parametrize("seed", range(HISTORIES))
def test_no_sale_is_charged_for_twice_or_lost_without_a_word(books, seed):
    """Sales, new numbers, dates and sizes, lines split between batches, voids and swapped numbers, around old and new entries, in a random order.

    What was sold is on an entry or listed to check. No more is charged for than was ever sold."""
    rng = random.Random(seed)
    other = books.world["lot"]("VAT45", 500)
    shape = rng.choice([LOT, BATCH, NUMBER])
    sales, told, lodged = [], [], []
    charged_for, months = defaultdict(Decimal), [JUL, AUG, SEP, OCT]

    def count(snapshot):
        for line in snapshot["lines"]:
            for row in line["removals"]:
                charged_for[row["invoice_id"]] += Decimal(row["quantity"])
        for row in snapshot["adjustments"]:
            charged_for[row["invoice_id"]] += Decimal(row["quantity"])

    for step in range(16):
        what = rng.choice(["sell", "sell", "number", "swap", "date", "size", "split", "lodge", "lodge"])
        day = rng.choice(months).replace(day=rng.choice((3, 12, 25)))
        if what == "sell" or not sales:
            units, lot = rng.randint(1, 6), rng.choice([books.lot, books.lot, other])
            sales.append({"invoice": books.sell(units, day, f"INV-{step}", lot), "now": units, "most": units})
            what, detail = "sell", (units, day, lot.supplier_batch_number)
        elif what == "lodge":
            if len(lodged) == len(months):
                continue
            month = months[len(lodged)]
            old = shape if len(lodged) < 2 else None
            count(books.lodge(month, old))
            lodged.append(month)
            detail = (month, old)
        else:
            sale, second = rng.choice(sales), rng.choice(sales)
            if what == "split" and sale.get("swapped"):
                continue  # two that swapped numbers and were both edited: old entries can't tell them apart
            if what == "number":
                books.change(sale["invoice"], f"INV-{100 + step}")
            elif what == "swap":
                a, b = sale["invoice"].invoice_number, second["invoice"].invoice_number
                books.change(sale["invoice"], b)
                books.change(second["invoice"], a)
                sale["swapped"] = second["swapped"] = True
            elif what == "date":
                books.change(sale["invoice"], day=day)
            elif what == "split":
                lots = rng.choice([[books.lot, books.lot], [books.lot, other], [other]])
                books.change(sale["invoice"], units=sale["now"], lots=lots)
            else:
                sale["now"] = rng.randint(0, 9)
                sale["most"] = max(sale["most"], sale["now"])
                books.change(sale["invoice"], units=sale["now"])
            detail = (sales.index(sale), sales.index(second), day, sale["now"])
        told.append(f"{what} {detail}")
    for month in [*months[len(lodged) :], NOV]:
        last = books.lodge(month)
        count(last)
    check = defaultdict(Decimal)
    for row in last.get("to_check", []):
        check[row["invoice_id"]] += Decimal(row["quantity"])
    told += [f"{s['invoice'].invoice_number}: {s['now']}, most {s['most']}" for s in sales]
    ids = [s["invoice"].xero_invoice_id for s in sales]
    told += [f"charged {[charged_for[i] for i in ids]}, to check {[check[i] for i in ids]}"]
    story = "\n".join(["", shape, *map(str, told)])
    assert sum(charged_for.values()) <= sum(s["most"] for s in sales), story
    # Two edited sales that swapped numbers can stand for each other, so this one is over all of them.
    assert sum(charged_for.values()) + sum(check.values()) >= sum(s["now"] for s in sales), story
    for sale, key in zip(sales, ids, strict=True):
        assert charged_for[key] <= sale["most"], story
