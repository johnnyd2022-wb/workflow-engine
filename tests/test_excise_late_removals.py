"""Every removal recorded after its period was lodged is carried into one later entry, once (EXCISE-LATE-SAME-REF).

Two removals can share the invoice or docket, the day and the amount and still be two removals; and a sale line that
is taken again (an edited invoice puts its stock back and re-allocates it) is one removal with a new record."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import copy
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.orm.attributes import flag_modified

from app.core.db.models.inventory_item import InventoryItem
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.compliant.models.excise import ExciseLodgement
from app.features.compliant.modules.nz_alcohol import excise
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice import XeroInvoice
from tests.product_outputs import output_for
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_excise import GIN, world  # noqa: F401
from tests.test_excise_per_cca import AUG, _dispatch_for_home_consumption, two_ccas  # noqa: F401

OTHER = "Navy Gin - final product"
SEPTEMBER, OCTOBER, NOVEMBER = date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1)
SOLD = date(2026, 9, 28)


def _draft(world, start, **licence):
    return excise.draft(world["db"], world["org"].id, start, "monthly", today=date(2026, 12, 20), **licence)


def _lodge(world, start, **licence):
    record = excise.lodge(
        world["db"], world["org"].id, start, "monthly", start, None, None, today=date(2026, 12, 20), **licence
    )
    world["db"].commit()
    return record


def _owed(world, start, **licence):
    return [(a["product"], a["item_id"]) for a in _draft(world, start, **licence)["adjustments"]]


def _add_line(world, invoice, lot, key, quantity="2"):
    row = SalesFifoAllocation(
        org_id=world["org"].id,
        xero_invoice_id=invoice.xero_invoice_id,
        xero_line_key=key,
        inventory_item_id=lot.id,
        product_name=lot.name,
        quantity=Decimal(quantity),
        unit=lot.unit,
    )
    world["db"].add(row)
    world["db"].commit()
    return row


def _without_record_ids(world, *drop):
    """Make every lodged entry look as it did before removals carried their record's id."""
    db = world["db"]
    for entry in db.query(ExciseLodgement).filter(ExciseLodgement.org_id == world["org"].id):
        snapshot = copy.deepcopy(entry.snapshot)
        for adjustment in snapshot["adjustments"]:
            for key in ("record", *drop):
                adjustment.pop(key, None)
        entry.snapshot = snapshot
        flag_modified(entry, "snapshot")
    db.commit()


@pytest.fixture
def carried(world):
    """September is lodged; INV-LATE (2 gin, 28 September) comes in late; October carries it and is lodged."""
    db, org = world["db"], world["org"]
    db.add(
        AlcoholProductProfile(
            org_id=org.id,
            inventory_name=OTHER,
            output_id=output_for(db, org.id, OTHER),
            product_type="spirits",
            pack_volume_ml=Decimal("700"),
            customs_product_code="2208.50.00",
        )
    )
    db.commit()
    gin, navy = world["lot"]("GIN", 50), world["lot"]("NAVY", 50, name=OTHER)
    _lodge(world, SEPTEMBER)
    invoice = world["sell"](gin, "2", SOLD, "INV-LATE")
    assert _owed(world, OCTOBER) == [(GIN, str(gin.id))]
    _lodge(world, OCTOBER)
    assert _owed(world, NOVEMBER) == []
    return {**world, "gin": gin, "navy": navy, "invoice": invoice}


LEGACY = pytest.mark.parametrize(
    "legacy",
    [None, (), ("output_id",), ("item_id", "output_id")],
    ids=["with-ids", "no-record-id", "lot-id-only", "no-ids-at-all"],
)


@LEGACY
def test_another_product_on_the_same_invoice_is_still_owed(carried, legacy):
    if legacy is not None:
        _without_record_ids(carried, *legacy)
    _add_line(carried, carried["invoice"], carried["navy"], "l2")
    assert _owed(carried, NOVEMBER) == [(OTHER, str(carried["navy"].id))]
    _lodge(carried, NOVEMBER)
    assert _owed(carried, date(2026, 12, 1)) == []


@LEGACY
def test_a_second_equal_line_of_the_same_lot_is_still_owed_once(carried, legacy):
    if legacy is not None:
        _without_record_ids(carried, *legacy)
    _add_line(carried, carried["invoice"], carried["gin"], "l2")
    assert _owed(carried, NOVEMBER) == [(GIN, str(carried["gin"].id))]
    _lodge(carried, NOVEMBER)
    assert _owed(carried, date(2026, 12, 1)) == []


@LEGACY
def test_a_line_taken_again_is_not_declared_twice(carried, legacy):
    """An edited invoice puts the line's stock back and takes it again, perhaps from another batch of the product."""
    if legacy is not None:
        _without_record_ids(carried, *legacy)
    db = carried["db"]
    again = carried["lot"]("GIN-2", 50)
    for lot in (carried["gin"], again):
        db.query(SalesFifoAllocation).filter(
            SalesFifoAllocation.xero_invoice_id == carried["invoice"].xero_invoice_id
        ).delete(synchronize_session=False)
        _add_line(carried, carried["invoice"], lot, "l1")
        assert _owed(carried, NOVEMBER) == []


def test_two_equal_late_lines_in_one_draft_are_both_carried(carried):
    for key in ("l2", "l3"):
        _add_line(carried, carried["invoice"], carried["gin"], key)
    assert len(_owed(carried, NOVEMBER)) == 2
    _lodge(carried, NOVEMBER)
    assert _owed(carried, date(2026, 12, 1)) == []


def test_lodged_entries_do_not_change(carried):
    db, org = carried["db"], carried["org"]
    before = {e.id: copy.deepcopy(e.snapshot) for e in db.query(ExciseLodgement).filter_by(org_id=org.id)}
    _add_line(carried, carried["invoice"], carried["navy"], "l2")
    drafts = [_draft(carried, start) for start in (SEPTEMBER, OCTOBER)]
    assert [d["status"] for d in drafts] == ["lodged", "lodged"]
    assert _owed(carried, NOVEMBER)
    db.expire_all()
    assert {e.id: e.snapshot for e in db.query(ExciseLodgement).filter_by(org_id=org.id)} == before


@pytest.mark.parametrize("legacy", [False, True], ids=["with-ids", "no-record-id"])
def test_a_second_dispatch_alike_in_every_way_is_still_owed(two_ccas, legacy):
    """Same lot, day, docket and amount: what stock found on arrival looks like (!965) when as much again turns up."""
    bond = {"licence_id": two_ccas["oss"].id}
    _lodge(two_ccas, AUG, **bond)
    _dispatch_for_home_consumption(two_ccas)
    assert len(_owed(two_ccas, SEPTEMBER, **bond)) == 1
    _lodge(two_ccas, SEPTEMBER, **bond)
    if legacy:
        _without_record_ids(two_ccas)
    assert _owed(two_ccas, OCTOBER, **bond) == []
    _dispatch_for_home_consumption(two_ccas)
    assert len(_owed(two_ccas, OCTOBER, **bond)) == 1
    _lodge(two_ccas, OCTOBER, **bond)
    assert _owed(two_ccas, NOVEMBER, **bond) == []


def test_a_declared_sale_taken_again_from_another_licences_stock_moves_between_their_entries(two_ccas):
    """INV-MAIN's 10 were declared by one licence and now come from the other's bond: a credit there, owed here."""
    db, org = two_ccas["db"], two_ccas["org"]
    main, bond = ({"licence_id": two_ccas[key].id} for key in ("lma", "oss"))
    _lodge(two_ccas, AUG, **main)
    _lodge(two_ccas, AUG, **bond)
    lots = {i.supplier_batch_number: i for i in db.query(InventoryItem).filter_by(org_id=org.id)}
    sold = db.query(SalesFifoAllocation).filter_by(org_id=org.id, inventory_item_id=lots["MAIN"].id).one()
    invoice = db.query(XeroInvoice).filter_by(org_id=org.id, xero_invoice_id=sold.xero_invoice_id).one()
    db.delete(sold)
    db.flush()
    _add_line(two_ccas, invoice, lots["BOND"], "l1", "10")
    from_main, from_bond = (_draft(two_ccas, SEPTEMBER, **licence) for licence in (main, bond))
    assert from_main["adjustments"] == []
    assert [(r["kind"], r["quantity"]) for r in from_main["returns"]] == [("sale_reduced", "10")]
    assert [(a["reference"], a["quantity"]) for a in from_bond["adjustments"]] == [("INV-MAIN", "10")]
    assert from_bond["returns"] == []
