"""A sale already declared and then changed: only the difference is owed, and a smaller sale is a possible credit
(EXCISE-LATE-GAPS). The edits go through the real Xero sync, which puts the line's stock back and takes it again."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import copy
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm.attributes import flag_modified

from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.organisation import Organisation
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.excise import ExciseLodgement, ExciseRate
from app.features.compliant.modules.nz_alcohol import excise, late_removals
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_traceability_config import SalesTraceabilityConfig
from app.features.crm.models.xero_invoice import XeroInvoice
from tests import test_crm as crm_fixtures
from tests.product_outputs import output_for
from tests.test_crm_contact_sync import _connect
from tests.test_xero_void_after_return import (
    PRODUCT,
    _batches,
    _return,
    _sync,
    _xero_sale,
    cleanup,  # noqa: F401  (autouse: clears this org's sales, returns and stock after each test)
)

db = crm_fixtures.db
org = crm_fixtures.org
# _xero_sale's invoice INV-900 is dated 1 December 2026.
DECEMBER, JANUARY, FEBRUARY, MARCH = date(2026, 12, 1), date(2027, 1, 1), date(2027, 2, 1), date(2027, 3, 1)
IDS = pytest.mark.parametrize("legacy", [False, True], ids=["with-ids", "entry-before-ids-were-kept"])


class Books:
    def __init__(self, db, org, monkeypatch):
        self.db, self.org, self.monkeypatch = db, org, monkeypatch

    def draft(self, start):
        return excise.draft(self.db, self.org.id, start, "monthly", today=date(2027, 6, 1))

    def lodge(self, start, legacy=False):
        record = excise.lodge(self.db, self.org.id, start, "monthly", start, None, None, today=date(2027, 6, 1))
        if legacy:
            snapshot = copy.deepcopy(record.snapshot)
            for row in [r for line in snapshot["lines"] for r in line["removals"]] + snapshot["adjustments"]:
                row.pop("invoice_id", None)
                row.pop("record", None)
            record.snapshot = snapshot
            flag_modified(record, "snapshot")
        self.db.commit()

    def edit(self, quantity, status="AUTHORISED"):
        _sync(self.db, self.org.id, self.monkeypatch, _xero_sale(status, quantity))

    def owed(self, start):
        return [Decimal(a["quantity"]) for a in self.draft(start)["adjustments"]]

    def credits(self, start):
        return [Decimal(r["quantity"]) for r in self.draft(start)["returns"] if r.get("kind") == "sale_reduced"]


@pytest.fixture
def books(db, org, monkeypatch):
    """INV-900 sold 6 bottles of 700 mL at 44% on 1 December (1.848 LAL)."""
    _connect(db, org.id)
    _batches(db, org.id, 20, 20)
    db.query(InventoryItem).filter_by(org_id=org.id).update({"unit": "bottles"})
    db.add(
        AlcoholProductProfile(
            org_id=org.id,
            inventory_name=PRODUCT,
            output_id=output_for(db, org.id, PRODUCT),
            product_type="spirits",
            pack_volume_ml=Decimal("700"),
            abv_percent=Decimal("44"),
            customs_product_code="2208.50.00",
        )
    )
    db.add(
        ExciseRate(
            org_id=org.id, tariff_item="2208.50.00", rate_per_lal=Decimal("64.10"), effective_from=date(2026, 7, 1)
        )
    )
    db.commit()
    books = Books(db, org, monkeypatch)
    books.edit(6)
    yield books
    db.rollback()
    for model in (ExciseLodgement, ExciseRate, AlcoholProductProfile):
        db.query(model).filter(model.org_id == org.id).delete(synchronize_session=False)
    db.commit()


@IDS
def test_more_sold_owes_only_the_extra(books, legacy):
    books.lodge(DECEMBER, legacy)
    books.edit(9)
    january = books.draft(JANUARY)
    (extra,) = january["adjustments"]
    assert (extra["quantity"], extra["lal"], extra["already_declared"]) == ("3", "0.924", "6")
    assert books.credits(JANUARY) == []


@IDS
def test_fewer_sold_is_a_possible_credit_and_takes_nothing_off(books, legacy):
    books.lodge(DECEMBER, legacy)
    before = books.draft(JANUARY)
    books.edit(4)
    january = books.draft(JANUARY)
    (credit,) = january["returns"]
    assert (credit["kind"], credit["quantity"], credit["declared"], credit["lal"]) == (
        "sale_reduced",
        "2",
        "6",
        "0.616",
    )
    assert (credit["reference"], credit["belongs_to_label"]) == ("INV-900", "December 2026")
    for key in ("adjustments", "lines", "entry", "total_lal", "total_duty", "problems"):
        assert january[key] == before[key], key


@IDS
def test_a_voided_sale_is_a_possible_credit_for_all_of_it(books, legacy):
    books.lodge(DECEMBER, legacy)
    books.edit(6, "VOIDED")
    assert (books.owed(JANUARY), books.credits(JANUARY)) == ([], [Decimal(6)])


@IDS
def test_units_carried_on_a_later_entry_count_as_declared(books, legacy):
    books.lodge(DECEMBER, legacy)
    books.edit(9)
    books.lodge(JANUARY, legacy)  # 6 in December's own entry, 3 carried on January's
    assert (books.owed(FEBRUARY), books.credits(FEBRUARY)) == ([], [])
    books.edit(10)
    assert (books.owed(FEBRUARY), books.credits(FEBRUARY)) == ([Decimal(1)], [])
    books.edit(5)
    assert (books.owed(FEBRUARY), books.credits(FEBRUARY)) == ([], [Decimal(4)])
    books.edit(6, "VOIDED")
    assert (books.owed(FEBRUARY), books.credits(FEBRUARY)) == ([], [Decimal(9)])


def test_a_sale_first_declared_as_a_late_one_and_then_edited(books):
    db, org = books.db, books.org
    books.edit(6, "VOIDED")
    books.lodge(DECEMBER)
    books.edit(6)
    assert books.owed(JANUARY) == [Decimal(6)]
    books.lodge(JANUARY)
    books.edit(8)
    assert books.owed(FEBRUARY) == [Decimal(2)]
    assert db.query(ExciseLodgement).filter_by(org_id=org.id).count() == 2


def test_a_credit_is_listed_on_one_lodged_entry_and_the_same_units_sold_again_owe_nothing(books):
    """Their duty was paid in December and never refunded (EXCISE-RETURNED-DUTY-PAID). Once a person says it was
    claimed back they are owed: ``test_an_answer_changed_after_lodging_is_owed_on_the_next_entry_once``."""
    books.lodge(DECEMBER)
    books.edit(4)
    books.lodge(JANUARY)
    assert (books.owed(FEBRUARY), books.credits(FEBRUARY)) == ([], [])
    assert books.credits(JANUARY) == [Decimal(2)]  # the lodged entry keeps it
    books.edit(6)
    assert (books.owed(FEBRUARY), books.credits(FEBRUARY)) == ([], [])
    books.edit(7)  # one more than was ever declared
    assert (books.owed(FEBRUARY), books.credits(FEBRUARY)) == ([Decimal(1)], [])
    books.lodge(FEBRUARY)
    assert (books.owed(MARCH), books.credits(MARCH)) == ([], [])


@IDS
def test_the_same_units_taken_again_owe_nothing(books, legacy):
    books.lodge(DECEMBER, legacy)
    books.edit(9)
    books.edit(6)
    assert (books.owed(JANUARY), books.credits(JANUARY)) == ([], [])


def test_a_sale_spread_over_two_batches_owes_only_the_extra(books):
    books.lodge(DECEMBER)
    books.edit(25)
    assert sum(books.owed(JANUARY)) == Decimal(19)
    books.lodge(JANUARY)
    books.edit(22)
    assert (books.owed(FEBRUARY), sum(books.credits(FEBRUARY))) == ([], Decimal(3))


def test_units_added_to_a_line_with_a_return_are_owed(books):
    """The extra units join the old sale record, which keeps its old date: they were never declared before."""
    db, org = books.db, books.org
    (sale,) = db.query(SalesFifoAllocation).filter_by(org_id=org.id)
    _return(db, org.id, sale.id, "resaleable", "2")
    books.lodge(DECEMBER)
    books.edit(9)
    assert (books.owed(JANUARY), books.credits(JANUARY)) == ([Decimal(3)], [])


@pytest.mark.parametrize("condition", ["resaleable", "destroyed"])
def test_a_void_after_a_return_does_not_credit_the_returned_units_twice(books, condition):
    db, org = books.db, books.org
    (sale,) = db.query(SalesFifoAllocation).filter_by(org_id=org.id)
    _return(db, org.id, sale.id, condition, "2")
    books.lodge(DECEMBER)
    books.edit(6, "VOIDED")
    assert (books.owed(JANUARY), books.credits(JANUARY)) == ([], [Decimal(4)])


def test_a_sale_waiting_for_its_batch_to_be_chosen_is_not_a_smaller_sale(books):
    db, org = books.db, books.org
    config = db.query(SalesTraceabilityConfig).filter_by(org_id=org.id).one_or_none()
    if config is None:
        config = SalesTraceabilityConfig(org_id=org.id)
        db.add(config)
    db.get(Organisation, org.id).go_live_date = date(2026, 11, 1)
    books.lodge(DECEMBER)
    config.matching_strategy = "manual"
    db.commit()
    books.edit(5)
    assert db.query(SalesFifoAllocation).filter_by(org_id=org.id).count() == 0
    assert (books.owed(JANUARY), books.credits(JANUARY)) == ([], [Decimal(1)])


def test_a_batch_moved_since_the_entry_is_not_a_smaller_sale(books):
    """Whether a lot is in the licensed area is read as it is now; the entry declared the sale all the same."""
    from app.core.db.models.stock_location import StockLocation

    db, org = books.db, books.org
    books.lodge(DECEMBER)
    shop = StockLocation(org_id=org.id, name="Shop", inside_licensed_area=False)
    db.add(shop)
    db.flush()
    (sale,) = db.query(SalesFifoAllocation).filter_by(org_id=org.id)
    db.get(InventoryItem, sale.inventory_item_id).location_id = shop.id
    db.commit()
    assert (books.owed(JANUARY), books.credits(JANUARY)) == ([], [])
    db.get(InventoryItem, sale.inventory_item_id).location_id = None
    db.flush()
    db.delete(shop)
    db.commit()


def test_two_invoices_with_one_number_are_never_mixed_up(books):
    """An old entry kept only the number. Shared by two invoices, it can't say which: no credit is made up."""
    db, org = books.db, books.org
    books.lodge(DECEMBER, legacy=True)
    db.add(
        XeroInvoice(
            org_id=org.id,
            xero_invoice_id="another",
            xero_tenant_id="t",
            invoice_type="ACCREC",
            status="AUTHORISED",
            invoice_number="INV-900",
            date=DECEMBER,
        )
    )
    db.commit()
    books.edit(4)
    assert books.credits(JANUARY) == []


def test_lodged_entries_never_change(books):
    db, org = books.db, books.org
    books.lodge(DECEMBER)
    snapshots = {}
    for quantity in (9, 4):
        books.edit(quantity)
        snapshots |= {e.id: copy.deepcopy(e.snapshot) for e in db.query(ExciseLodgement).filter_by(org_id=org.id)}
        december = books.draft(DECEMBER)
        assert (december["status"], december["total_lal"]) == ("lodged", "1.848")
        books.lodge(JANUARY if quantity == 9 else FEBRUARY)
        db.expire_all()
        for entry in db.query(ExciseLodgement).filter(ExciseLodgement.id.in_(snapshots)):
            assert entry.snapshot == snapshots[entry.id]


def test_only_the_extra_units_of_a_declared_sale_are_in_the_totals_and_a_credit_takes_nothing_off(books):
    books.lodge(DECEMBER)  # 6 bottles
    books.edit(9)
    january = books.draft(JANUARY)
    (line,) = january["entry"]["lines"]
    assert (line["duty"], january["entry"]["total_duty"]) == ("59.23", "59.23")  # 3 x 0.7 L x 44% x $64.10
    books.edit(4)
    assert books.credits(JANUARY) == [Decimal(2)] and Decimal(books.draft(JANUARY)["entry"]["total"]) == 0


def test_a_late_sale_comes_off_stock_like_any_other(books):
    def in_stock():
        books.db.expire_all()
        return sum(i.quantity for i in books.db.query(InventoryItem).filter_by(org_id=books.org.id))

    books.edit(6, "VOIDED")
    books.lodge(DECEMBER)
    assert in_stock() == 40
    books.edit(6)  # the December sale arrives after December was lodged
    assert in_stock() == 34 and Decimal(books.draft(JANUARY)["entry"]["total_duty"]) == Decimal("118.46")
    books.lodge(JANUARY)
    assert in_stock() == 34


def test_a_sale_left_out_and_then_edited_owes_only_what_was_added(books):
    books.edit(6, "VOIDED")
    books.lodge(DECEMBER)
    books.edit(6)
    (whole,) = books.draft(JANUARY)["adjustments"]
    row = late_removals.leave_out(
        books.db,
        books.org.id,
        JANUARY,
        "monthly",
        record=whole["record"],
        belongs_to=DECEMBER,
        quantity=Decimal(6),
        reason="Amended December",
        user_id=None,
        today=date(2027, 6, 1),
    )
    books.db.commit()
    assert books.owed(JANUARY) == []
    books.edit(8)  # its stock is taken again in new records
    assert books.owed(JANUARY) == [Decimal(2)]
    late_removals.put_back(books.db, books.org.id, row.id, None)
    books.db.commit()
    assert sum(books.owed(JANUARY)) == Decimal(8)


@pytest.mark.parametrize("closed", [False, True])
@pytest.mark.parametrize("quantity", [6, 9, 4])
def test_redated_sale_reconciles_once(books, closed, quantity):
    books.lodge(DECEMBER)
    original = copy.deepcopy(books.draft(DECEMBER)["lines"])
    if closed:
        books.lodge(JANUARY)
    invoice = _xero_sale("AUTHORISED", quantity)
    invoice.date = JANUARY
    _sync(books.db, books.org.id, books.monkeypatch, invoice)
    start = FEBRUARY if closed else JANUARY
    draft = books.draft(start)
    assert Decimal(draft["total_lal"]) == max(quantity - 6, 0) * Decimal("0.308")
    assert books.credits(start) == ([2] if quantity == 4 else [])
    assert books.draft(DECEMBER)["lines"] == original
    books.lodge(start)
    assert not books.owed(MARCH)
    assert not books.credits(MARCH)
