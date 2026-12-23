"""Changing a product's pack size leaves what past sales are reported as alone (SALES-NX-REPORT-UNITS-RESIZED)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.features.compliant.modules.nz_alcohol import excise
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.repositories.xero_invoice_repo import XeroInvoiceRepository
from app.features.crm.sales_calendar import sales_today
from app.features.crm.services import sales_sources
from tests import test_sales_mixed_sources as mixed_sources
from tests.factories import OrganisationFactory
from tests.org_purge import purge_orgs
from tests.sales_xero_helpers import sync
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_invoices import _draft, _line
from tests.test_sales_mixed_sources import REVENUE, UNITS, _agree, _get, _pages
from tests.test_sales_overlaps import _approve, _stock

db = mixed_sources.db
shop = mixed_sources.shop
xero_calls = mixed_sources.xero_calls
xero = mixed_sources.xero
sold = mixed_sources.sold
mixed = mixed_sources.mixed
_leave_nothing = mixed_sources._leave_nothing


def _resize(db, org_id, size):
    db.query(ProductMapping).filter_by(org_id=org_id).update({"units_per_line": size})
    db.commit()


def _customs_sales(db, org_id):
    removed = excise._removals(db, org_id, sales_today() - timedelta(days=5), sales_today() + timedelta(days=1))
    return sum(r.quantity for r in removed if r.kind == "sale")


def _margin_units(shop):
    window = {"from": (sales_today() - timedelta(days=5)).isoformat()[:7], "to": sales_today().isoformat()[:7]}
    rows = _get(shop, "/api/core/costing/margins", **window)["rows"]
    return sum(float(row["units"]) for row in rows), [float(row["cost"] or 0) for row in rows]


def test_past_sales_keep_their_units_on_every_page(db, shop, mixed):
    """14 units sold one at a time; the products are then changed to cases of 6."""
    before, recalled = _pages(db, shop, mixed)
    _agree(before)
    margins, customs = _margin_units(shop), _customs_sales(db, shop.org_id)
    _resize(db, shop.org_id, 6)
    after, still_recalled = _pages(db, shop, mixed)
    _agree(after)
    assert (after, still_recalled) == (before, recalled)
    assert _margin_units(shop) == margins, "a credit takes off what was sold too"
    assert _customs_sales(db, shop.org_id) == customs == 14
    # Nor after the next sync and match.
    sync(db, shop.org_id)
    assert shop.client.post("/api/crm/matching/run").status_code == 200
    _agree(_pages(db, shop, mixed)[0])
    assert _stock(db, shop) == 12


def test_a_new_sale_uses_the_new_size(db, shop, mixed):
    _resize(db, shop.org_id, 6)
    assert shop.client.put("/api/crm/invoice-destination", json={"issue_invoices_in": "bize"}).status_code == 200
    _approve(shop, _draft(shop, [_line(shop, quantity=1)], invoice_date=sales_today().isoformat())["id"])
    pages, _recalled = _pages(db, shop, mixed)
    # The overview's own summary counts invoice units, not stock units.
    money, _units = pages.pop("overview")
    assert money == REVENUE + 10
    _agree(pages, REVENUE + 10, UNITS + 6)
    assert _stock(db, shop) == 6


def test_replacing_the_product_rule_keeps_past_units_too(db, shop, mixed):
    """The rule for Xero's code is turned off and a new one made, as a case of 6."""
    old = db.query(ProductMapping).filter_by(org_id=shop.org_id, xero_description_pattern=mixed_sources.connect.CODE)
    fields = old.with_entities(
        ProductMapping.biz_e_source_output_id,
        ProductMapping.xero_description_pattern,
        ProductMapping.match_type,
    ).one()
    old.update({"is_active": False})
    db.add(ProductMapping(org_id=shop.org_id, biz_e_product_name="Case of gin", units_per_line=6, **fields._asdict()))
    db.commit()
    pages, _recalled = _pages(db, shop, mixed)
    _agree(pages)


def test_a_sale_never_matched_to_a_batch_follows_the_size_now(db, shop, mixed):
    """Nothing was recorded with it, so there is nothing else to go by."""
    sale = db.query(XeroInvoice).filter_by(org_id=shop.org_id, invoice_number="INV-3").one()  # 4 units
    db.query(SalesFifoAllocation).filter_by(org_id=shop.org_id, xero_invoice_id=sale.xero_invoice_id).delete()
    db.commit()
    _resize(db, shop.org_id, 6)
    rows = _get(shop, "/api/crm/analytics/rankings", entity="products")["rankings"]
    assert sum(row["total_qty"] for row in rows) == UNITS - 4 + 24


def test_the_cached_overview_notices_a_size_recorded_later(db, shop, mixed):
    before = _get(shop, "/api/crm/overview")["top_products"]
    db.query(SalesFifoAllocation).filter_by(org_id=shop.org_id).update({"units_per_line": 2})
    db.commit()
    after = _get(shop, "/api/crm/overview")["top_products"]
    # The two Xero sales counted (6 units) double; biz-e's lines keep their own size.
    assert (sum(p["total_qty"] for p in before), sum(p["total_qty"] for p in after)) == (UNITS, UNITS + 6)


def test_another_organisations_size_for_the_same_xero_ids_is_not_used(db, shop, mixed):
    other = OrganisationFactory()
    db.commit()
    other_id = other.id
    try:
        mine = db.query(SalesFifoAllocation).filter_by(org_id=shop.org_id).first()
        db.add(
            SalesFifoAllocation(
                org_id=other_id,
                xero_invoice_id=mine.xero_invoice_id,
                xero_line_key=mine.xero_line_key,
                inventory_item_id=mine.inventory_item_id,
                product_name="Theirs",
                quantity=9,
                unit="bottles",
                units_per_line=9,
            )
        )
        db.commit()
        _agree(_pages(db, shop, mixed)[0])
        sizes = XeroInvoiceRepository(db)._matched_sizes(other_id)
        assert dict(sizes) == {(mine.xero_invoice_id, mine.xero_line_key): {9}}
    finally:
        db.rollback()
        db.query(SalesFifoAllocation).filter_by(org_id=other_id).delete()
        db.commit()
        purge_orgs(db, [other_id])
        db.commit()


def test_a_line_xero_gave_no_id_finds_its_size_by_position(db, shop, mixed):
    sale = db.query(XeroInvoice).filter_by(org_id=shop.org_id, invoice_number="INV-3").one()
    line = db.query(XeroInvoiceLineItem).filter_by(org_id=shop.org_id, invoice_id=sale.id).one()
    db.query(SalesFifoAllocation).filter_by(org_id=shop.org_id, xero_invoice_id=sale.xero_invoice_id).update(
        {"xero_line_key": "position:1"}
    )
    line.xero_line_item_id = None
    db.commit()
    _resize(db, shop.org_id, 6)
    _agree(_pages(db, shop, mixed)[0])


@pytest.mark.parametrize(
    ("on_line", "on_sale_lines", "size"),
    [(3, {6}, 3), (None, {6}, 6), (None, {None, 6}, 6), (None, {2, 6}, None), (None, {None}, None), (None, (), None)],
)
def test_which_size_a_past_sale_was(on_line, on_sale_lines, size):
    assert sales_sources.sold_size(on_line, on_sale_lines) == size


def test_one_product_sold_at_two_sizes_adds_both():
    mapping = ProductMapping(units_per_line=12)
    assert sales_sources.stock_units({"total_qty": 6, "qty_by_size": {1: 2, 6: 3, None: 1}}, mapping) == 2 + 18 + 12
    assert sales_sources.stock_units({"total_qty": 2}, mapping) == 24
