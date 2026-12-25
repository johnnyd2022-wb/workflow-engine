"""NAMEID-FIFO: sales draw finished stock by the workflow output it was made from, never by name.

Two workflows here each make a finished product called "Gin 700ml". Every test that matters
gives the OTHER product the older (first-to-drain) stock, so a name-keyed path would take it.
"""

from __future__ import annotations

import importlib
import json
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from app.core.db.models.inventory_item import InventoryItem, InventoryType
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.lot_hold import LotHold
from app.core.db.models.organisation import Organisation
from app.core.db.models.process import ProcessCategory
from app.core.db.models.step import Step
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.db.repositories.process_repo import ProcessRepository
from app.core.domain.library_stock import library_output_id
from app.core.services.product_identity import output_labels, product_outputs
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_return import SalesReturn
from app.features.crm.models.sales_traceability_config import SalesTraceabilityConfig
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services import sales_returns
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from tests.dag_traversal_helpers import clear_org_synthetic_data
from tests.test_compliant_routes import _admin_client, flask_app  # noqa: F401 -- fixture re-export
from tests.uuid_text import UUID_RE

NAME = "Gin 700ml"
TODAY = date.today()


def _cleanup(db, org_id):
    db.rollback()
    for model in (SalesReturn, LotHold, SalesFifoAllocation, InventoryMovement):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    for model in (
        XeroCreditNoteLine,
        XeroCreditNote,
        XeroInvoiceLineItem,
        XeroInvoice,
        ProductMapping,
        SalesTraceabilityConfig,
    ):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    db.commit()
    clear_org_synthetic_data(db, org_id)
    db.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    db.commit()


class Shop:
    """One org with two workflows whose finished product shares a name."""

    def __init__(self, db, org, client=None):
        self.db, self.org, self.client = db, org, client
        self.repo = InventoryRepository(db)
        self.a = self.product("Navy Strength")
        self.b = self.product("Seasonal Batch")

    def product(self, workflow, name=NAME):
        output_id = uuid4()
        procs = ProcessRepository(self.db)
        process = procs.create_process(self.org.id, workflow, category=ProcessCategory.MANUFACTURING, is_draft=False)
        procs.add_step(
            process_id=process.id,
            org_id=self.org.id,
            step_number=1,
            position=1000,
            name="Bottle",
            inputs=[],
            outputs=[{"id": str(output_id), "name": name, "quantity": 1, "unit": "bottles"}],
        )
        self.db.commit()
        return output_id

    def lot(self, output_id, batch, qty="10", name=NAME, made=None):
        return self.repo.create_inventory_item(
            org_id=self.org.id,
            name=name,
            quantity=qty,
            unit="bottles",
            inventory_type=InventoryType.FINAL_PRODUCT.value,
            supplier_batch_number=f"B-{batch}-{uuid4().hex[:4]}",
            purchase_date=made or TODAY - timedelta(days=100 - batch),
            source_output_id=output_id,
            extra_data={"batch_number": batch},
        )

    def mapping(self, output_id, pattern, name=NAME):
        mapping = ProductMapping(
            org_id=self.org.id,
            biz_e_product_name=name,
            biz_e_source_output_id=output_id,
            xero_description_pattern=pattern,
            match_type="exact",
        )
        self.db.add(mapping)
        self.db.commit()
        return mapping

    def invoice(self, description, qty, day=None):
        invoice = XeroInvoice(
            org_id=self.org.id,
            xero_invoice_id=f"inv-{uuid4()}",
            xero_tenant_id="t",
            invoice_type="ACCREC",
            status="AUTHORISED",
            invoice_number=f"INV-{uuid4().hex[:5]}",
            date=day or TODAY,
        )
        self.db.add(invoice)
        self.db.flush()
        line = XeroInvoiceLineItem(
            org_id=self.org.id,
            invoice_id=invoice.id,
            xero_line_item_id=f"l-{uuid4()}",
            description=description,
            quantity=Decimal(qty),
        )
        self.db.add(line)
        self.db.commit()
        return invoice, line

    def reconcile(self):
        summary = SalesTraceabilityService(self.db).reconcile_org(self.org.id)
        self.db.commit()
        return summary

    def qty(self, item):
        self.db.expire_all()
        return Decimal(str(self.db.get(InventoryItem, item.id).quantity))

    def allocated_lots(self):
        return {
            a.inventory_item_id
            for a in self.db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == self.org.id)
        }


@pytest.fixture
def shop(db, flask_app):  # noqa: F811
    org, client = _admin_client(db, flask_app)
    yield Shop(db, org, client)
    _cleanup(db, org.id)


# --- the FIFO itself -------------------------------------------------------------------------


@pytest.mark.parametrize("sold", ["a", "b"])
def test_fifo_takes_only_the_named_products_lots_never_a_same_named_other(shop, sold):
    a_old, b_old = shop.lot(shop.a, 1), shop.lot(shop.b, 1)
    a_new, b_new = shop.lot(shop.a, 2), shop.lot(shop.b, 2)
    target = shop.a if sold == "a" else shop.b
    consumed = shop.repo.consume_final_product_fifo(shop.org.id, target, "15")
    mine, theirs = ((a_old, a_new), (b_old, b_new)) if sold == "a" else ((b_old, b_new), (a_old, a_new))
    assert {row["inventory_item_id"] for row in consumed} == {str(mine[0].id), str(mine[1].id)}
    assert [shop.qty(mine[0]), shop.qty(mine[1])] == [Decimal(0), Decimal(5)]
    assert [shop.qty(theirs[0]), shop.qty(theirs[1])] == [Decimal(10), Decimal(10)]


def test_fifo_never_takes_a_lot_with_no_output_even_when_the_name_matches(shop):
    legacy = shop.repo.create_inventory_item(
        org_id=shop.org.id, name=NAME, quantity="50", unit="bottles", inventory_type="final_product"
    )
    shop.lot(shop.a, 1, qty="3")
    with pytest.raises(ValueError, match="Insufficient stock"):
        shop.repo.consume_final_product_fifo(shop.org.id, shop.a, "5")
    assert shop.qty(legacy) == Decimal(50)


def test_fifo_refuses_a_name_where_the_output_id_goes(shop):
    shop.lot(shop.a, 1)
    with pytest.raises(ValueError, match="workflow output"):
        shop.repo.consume_final_product_fifo(shop.org.id, NAME, "1")


def test_a_long_or_text_batch_number_never_stops_matching(shop):
    """A date as the batch number (20261226001) is too big for an integer, and the API stores whatever it is
    given. Numbers still go lowest first; anything else follows, oldest first."""
    text = shop.lot(shop.a, 90, qty="2")
    text.extra_data = {"batch_number": "WB-26-041"}
    none = shop.lot(shop.a, 95, qty="2")
    none.extra_data = {}
    shop.db.commit()
    long = shop.lot(shop.a, 20261226001, qty="2", made=TODAY)
    seven = shop.lot(shop.a, 7, qty="2", made=TODAY)
    ten = shop.lot(shop.a, 10, qty="2", made=TODAY - timedelta(days=200))
    shop.mapping(shop.a, "Navy gin")
    for lot in (seven, ten, long, text, none):  # the order they are sold in
        shop.invoice("Navy gin", "2")
        assert shop.reconcile()["allocated"] == 1
        assert shop.qty(lot) == 0


def test_renaming_the_product_and_its_lots_does_not_change_which_lots_drain(shop):
    a_lot, b_lot = shop.lot(shop.a, 2), shop.lot(shop.b, 1)
    shop.mapping(shop.a, "Navy gin")
    # Rename A everywhere a name lives: its lots, its workflow output and its mapping's label,
    # and give B the name A used to have.
    a_lot.name = "Navy Strength Gin 700ml"
    step = shop.db.query(Step).filter(Step.org_id == shop.org.id, Step.outputs.contains([{"id": str(shop.a)}])).one()
    step.outputs = [{**step.outputs[0], "name": "Navy Strength Gin 700ml"}]
    shop.db.query(ProductMapping).filter(ProductMapping.org_id == shop.org.id).update(
        {ProductMapping.biz_e_product_name: "Navy Strength Gin 700ml"}
    )
    shop.db.commit()
    shop.invoice("Navy gin", "4")
    assert shop.reconcile()["allocated"] == 1
    assert shop.qty(a_lot) == Decimal(6)
    assert shop.qty(b_lot) == Decimal(10)


# --- the Xero sale sync ----------------------------------------------------------------------


def _xero_invoice(description, quantity):
    line = SimpleNamespace(
        line_item_id=uuid4(),
        description=description,
        item_code=None,
        quantity=Decimal(quantity),
        unit_amount=Decimal("50"),
        line_amount=Decimal(quantity) * 50,
        account_code="200",
        tax_type="OUTPUT2",
        tax_amount=Decimal(0),
        discount_rate=None,
        tracking=None,
    )
    return SimpleNamespace(
        invoice_id=uuid4(),
        contact=None,
        invoice_number=f"INV-{uuid4().hex[:5]}",
        reference=None,
        type="ACCREC",
        status="AUTHORISED",
        sub_total=line.line_amount,
        total_tax=Decimal(0),
        total=line.line_amount,
        amount_due=line.line_amount,
        amount_paid=Decimal(0),
        currency_code=None,
        date=TODAY,
        due_date=TODAY,
        fully_paid_on_date=None,
        updated_date_utc=None,
        line_items=[line],
    )


def test_xero_sync_end_to_end_each_sale_takes_its_own_products_stock(shop):
    from app.features.crm.services.xero_sync_service import XeroSyncService

    a_lot = shop.lot(shop.a, 2)
    b_lot = shop.lot(shop.b, 1)  # older: a name-keyed FIFO would drain it for either sale
    shop.mapping(shop.a, "Navy Strength Gin")
    shop.mapping(shop.b, "Seasonal Gin")
    invoices = [_xero_invoice("Navy Strength Gin", "3"), _xero_invoice("Seasonal Gin", "4")]
    api = SimpleNamespace(get_all_invoices=lambda **_: invoices)

    result = XeroSyncService(shop.db)._sync_invoices(api, shop.org.id, "t", incremental=True)
    shop.db.commit()

    assert result.sales_allocated == 2
    assert shop.qty(a_lot) == Decimal(7)
    assert shop.qty(b_lot) == Decimal(6)
    by_mapping = {
        (a.product_mapping_id, a.inventory_item_id)
        for a in shop.db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == shop.org.id)
    }
    assert len(by_mapping) == 2
    # Sync again: nothing moves.
    XeroSyncService(shop.db)._sync_invoices(api, shop.org.id, "t", incremental=True)
    shop.db.commit()
    assert (shop.qty(a_lot), shop.qty(b_lot)) == (Decimal(7), Decimal(6))


def test_library_stock_is_its_own_product_sold_by_its_own_mapping_never_by_a_bottle_sale(shop):
    """A run's part-filled remainder (plan 1.2) is sellable through its own mapping, by identity."""
    from app.core.db.models.step import Step
    from app.core.db.repositories.execution_repo import ExecutionRepository

    process_id = (
        shop.db.query(Step.process_id)
        .filter(Step.org_id == shop.org.id, Step.outputs.contains([{"id": str(shop.a)}]))
        .scalar()
    )
    execution = ExecutionRepository(shop.db).create_execution(org_id=shop.org.id, process_id=process_id)
    shop.db.commit()
    step = execution.execution_steps[0]
    done = shop.client.post(
        f"/api/core/executions/{execution.id}/steps/{step.id}/complete",
        json={
            "actual_inputs": [],
            "actual_outputs": [{"name": NAME, "quantity": 6, "unit": "bottles", "library_remainder_ml": "350"}],
            "execution_data": {},
        },
    )
    assert done.status_code == 200, done.get_json()
    made = shop.db.query(InventoryItem).filter(InventoryItem.source_execution_step_id == step.id).all()
    (bottles,) = [i for i in made if not (i.extra_data or {}).get("library_stock")]
    (library,) = [i for i in made if (i.extra_data or {}).get("library_stock")]
    assert bottles.source_output_id == shop.a
    assert library.source_output_id == library_output_id(shop.a) != shop.a

    # Selling 7 bottles takes the 6 bottles and stops: the mL are never drawn as bottles.
    shop.mapping(shop.a, "Navy Strength Gin")
    shop.mapping(library.source_output_id, "Navy Strength Gin library", name=library.name)
    shop.invoice("Navy Strength Gin", "7")
    shop.invoice("Navy Strength Gin library", "200")
    summary = shop.reconcile()
    assert (shop.qty(bottles), shop.qty(library)) == (Decimal(6), Decimal(150))
    assert summary["allocated"] == 1
    # It is offered by name in the product picker, never by id.
    labels = {p["label"] for p in shop.client.get("/api/crm/matching").get_json()["products"]}
    assert library.name in labels


def test_a_mapping_with_no_output_lands_in_review_and_takes_nothing(shop):
    a_lot, b_lot = shop.lot(shop.a, 1), shop.lot(shop.b, 1)
    legacy = shop.mapping(None, "Gin 700ml")  # names "Gin 700ml", which two workflows make
    shop.invoice("Gin 700ml", "2")

    summary = shop.reconcile()

    assert summary.get("needs_product") == 1 and not summary.get("allocated")
    assert (shop.qty(a_lot), shop.qty(b_lot)) == (Decimal(10), Decimal(10))
    queue = shop.client.get("/api/crm/matching").get_json()
    row = next(r for r in queue["unmatched"] if r["reason"] == "needs_product")
    assert row["product_mapping_id"] == str(legacy.id) and row["source_output_id"] is None
    assert "Pick the product" in row["message"]
    labels = sorted(p["label"] for p in queue["products"])
    assert labels == ["Navy Strength – Gin 700ml", "Seasonal Batch – Gin 700ml"]

    # The owner picks the product by id; the next run takes that product's stock and only it.
    put = shop.client.put(f"/api/crm/product-mappings/{legacy.id}", json={"biz_e_source_output_id": str(shop.b)})
    assert put.status_code == 200, put.get_json()
    assert shop.reconcile()["allocated"] == 1
    assert (shop.qty(a_lot), shop.qty(b_lot)) == (Decimal(10), Decimal(8))


def test_review_rows_label_colliding_products_and_show_no_ids(shop):
    shop.lot(shop.a, 1, qty="1")
    shop.mapping(shop.a, "Navy Strength Gin")
    shop.mapping(None, "House gin")
    shop.invoice("Navy Strength Gin", "5")  # short of stock: listed as no_stock
    shop.invoice("House gin", "1")
    queue = shop.client.get("/api/crm/matching").get_json()
    rows = {r["reason"]: r for r in queue["unmatched"]}
    assert rows["no_stock"]["product_label"] == "Navy Strength – Gin 700ml"
    for row in queue["unmatched"]:
        for key in ("product_label", "message", "product_name", "description"):
            assert not UUID_RE.findall(str(row.get(key) or "")), (key, row[key])


def test_review_stock_counts_only_the_mapped_products_lots(shop):
    shop.lot(shop.b, 1, qty="50")  # plenty of the other "Gin 700ml"
    shop.lot(shop.a, 1, qty="2")
    shop.mapping(shop.a, "Navy Strength Gin")
    shop.mapping(shop.b, "Seasonal Gin")  # mapped too, so its stock is loaded; it must not count
    shop.client.put(
        "/api/crm/traceability-config",
        json={"matching_strategy": "manual", "manual_review_days": 7, "strict_mapping": False},
    )
    shop.invoice("Navy Strength Gin", "5")
    rows = shop.client.get("/api/crm/matching").get_json()["unmatched"]
    assert [(r["reason"], r["available"]) for r in rows] == [("no_stock", "2")]


def test_matching_views_exclude_held_stock_that_fifo_cannot_consume(shop):
    blocked = shop.lot(shop.a, 1, qty="10")
    available = shop.lot(shop.a, 2, qty="2")
    assert (
        shop.client.post(f"/api/core/inventory/{blocked.id}/holds", json={"reason": "Awaiting inspection"}).status_code
        == 201
    )
    shop.mapping(shop.a, "Navy Strength Gin")
    _manual(shop)
    shop.invoice("Navy Strength Gin", "5")

    candidates = shop.client.get(f"/api/crm/matching/candidates?source_output_id={shop.a}").get_json()
    assert [lot["inventory_item_id"] for lot in candidates["batches"]] == [str(available.id)]
    rows = shop.client.get("/api/crm/matching").get_json()["unmatched"]
    assert [(row["reason"], row["available"]) for row in rows] == [("no_stock", "2")]


# --- manual matching -------------------------------------------------------------------------


def _manual(shop):
    shop.client.put(
        "/api/crm/traceability-config",
        json={"matching_strategy": "manual", "manual_review_days": 7, "strict_mapping": False},
    )


def test_candidates_are_the_mapped_products_batches_by_output_id(shop):
    a_lot, b_lot = shop.lot(shop.a, 1), shop.lot(shop.b, 1)
    response = shop.client.get(f"/api/crm/matching/candidates?source_output_id={shop.a}")
    assert response.status_code == 200
    assert [b["inventory_item_id"] for b in response.get_json()["batches"]] == [str(a_lot.id)]
    assert str(b_lot.id) not in response.get_data(as_text=True)
    # The old name parameter is gone: a name can't say which product.
    assert shop.client.get(f"/api/crm/matching/candidates?product={NAME}").status_code == 400


def test_manual_assign_refuses_the_same_named_other_products_batch(shop):
    _manual(shop)
    a_lot, b_lot = shop.lot(shop.a, 1), shop.lot(shop.b, 1)
    shop.mapping(shop.a, "Navy Strength Gin")
    invoice, line = shop.invoice("Navy Strength Gin", "2")
    shop.reconcile()
    body = {
        "invoice_id": invoice.xero_invoice_id,
        "line_key": line.xero_line_item_id,
        "picks": [{"inventory_item_id": str(b_lot.id), "quantity": "2"}],
    }
    refused = shop.client.post("/api/crm/matching/assign", json=body)
    assert refused.status_code == 400 and "isn't" in refused.get_json()["error"]
    assert shop.qty(b_lot) == Decimal(10)
    body["picks"][0]["inventory_item_id"] = str(a_lot.id)
    assert shop.client.post("/api/crm/matching/assign", json=body).status_code == 200
    assert shop.qty(a_lot) == Decimal(8)


def test_lines_to_assign_carry_the_output_id_the_picker_asks_with(shop):
    _manual(shop)
    shop.lot(shop.a, 1)
    shop.mapping(shop.a, "Navy Strength Gin")
    shop.invoice("Navy Strength Gin", "1")
    shop.reconcile()
    row = shop.client.get("/api/crm/matching").get_json()["to_assign"][0]
    assert row["source_output_id"] == str(shop.a)
    assert row["product_label"] == "Navy Strength – Gin 700ml"


# --- the API ---------------------------------------------------------------------------------


def test_consume_fifo_api_takes_an_output_id_not_a_name(shop):
    a_lot, b_lot = shop.lot(shop.a, 2), shop.lot(shop.b, 1)
    by_name = shop.client.post("/api/core/inventory/consume-fifo", json={"name": NAME, "quantity": "1"})
    assert by_name.status_code == 400
    ok = shop.client.post("/api/core/inventory/consume-fifo", json={"source_output_id": str(shop.a), "quantity": "3"})
    assert ok.status_code == 200, ok.get_json()
    assert [row["inventory_item_id"] for row in ok.get_json()["consumed"]] == [str(a_lot.id)]
    assert (shop.qty(a_lot), shop.qty(b_lot)) == (Decimal(7), Decimal(10))


def test_another_orgs_output_id_drains_nothing_and_cannot_be_stamped_on_stock(db, shop, flask_app):  # noqa: F811
    other_org, other_client = _admin_client(db, flask_app)
    try:
        theirs = Shop(db, other_org, other_client)
        their_lot = theirs.lot(theirs.a, 1)
        response = shop.client.post(
            "/api/core/inventory/consume-fifo", json={"source_output_id": str(theirs.a), "quantity": "1"}
        )
        assert response.status_code == 400
        assert theirs.qty(their_lot) == Decimal(10)
        with pytest.raises(ValueError, match="not a product output"):
            shop.lot(theirs.a, 1)
    finally:
        _cleanup(db, other_org.id)


# --- returns ---------------------------------------------------------------------------------


def _credited(shop, sold_lot, mapping, *, quantity="2"):
    allocation = SalesFifoAllocation(
        org_id=shop.org.id,
        xero_invoice_id="inv-1",
        xero_line_key="line-1",
        inventory_item_id=sold_lot.id,
        product_mapping_id=None,  # made before allocations recorded their mapping
        product_name=NAME,
        quantity=Decimal("4"),
        unit="bottles",
    )
    note = XeroCreditNote(
        org_id=shop.org.id,
        xero_credit_note_id=f"cn-{uuid4()}",
        xero_tenant_id="t",
        number="CN-1",
        status="AUTHORISED",
        total=Decimal("100"),
        date=TODAY,
        allocated_invoice_ids=["inv-1"],
    )
    shop.db.add_all([allocation, note])
    shop.db.flush()
    line = XeroCreditNoteLine(
        org_id=shop.org.id,
        credit_note_id=note.id,
        line_key="cn-1",
        description="gin",
        quantity=Decimal(quantity),
        line_amount=Decimal("100"),
        product_mapping_id=mapping.id,
    )
    shop.db.add(line)
    shop.db.commit()
    return allocation, line


def test_a_return_finds_the_sale_line_by_product_identity_not_name(shop):
    a_lot, b_lot = shop.lot(shop.a, 1), shop.lot(shop.b, 1)
    a_map = shop.mapping(shop.a, "Navy Strength Gin")
    b_map = shop.mapping(shop.b, "Seasonal Gin")
    # Both products sold on the same invoice; B's line is the newer, which a name match picks first.
    _credited(shop, a_lot, a_map)
    _, b_credit_line = _credited(shop, b_lot, b_map)
    shop.db.query(XeroCreditNoteLine).filter(XeroCreditNoteLine.org_id == shop.org.id).update(
        {XeroCreditNoteLine.product_mapping_id: a_map.id}, synchronize_session=False
    )
    shop.db.commit()

    ret = sales_returns.record_return(
        shop.db,
        shop.org.id,
        None,
        condition="resaleable",
        quantity="2",
        received_on=TODAY,
        credit_note_line_id=b_credit_line.id,
    )
    shop.db.commit()

    assert ret.original_lot_id == a_lot.id
    assert shop.qty(a_lot) == Decimal(12)
    assert shop.qty(b_lot) == Decimal(10)


def test_a_return_into_a_new_lot_keeps_the_products_identity_and_sells_again(shop):
    a_lot = shop.lot(shop.a, 1)
    shop.lot(shop.b, 0)  # the other "Gin 700ml", older
    a_map = shop.mapping(shop.a, "Navy Strength Gin")
    _, line = _credited(shop, a_lot, a_map)
    ret = sales_returns.record_return(
        shop.db, shop.org.id, None, condition="damaged", quantity="1", received_on=TODAY, credit_note_line_id=line.id
    )
    shop.db.commit()
    new_lot = shop.db.get(InventoryItem, ret.resulting_lot_id)
    assert new_lot.id != a_lot.id and new_lot.source_output_id == shop.a


def test_a_credited_product_with_no_sale_line_reads_its_unit_by_identity(shop):
    shop.lot(shop.b, 0)  # the other "Gin 700ml" is counted in cases
    shop.db.query(InventoryItem).filter(InventoryItem.source_output_id == shop.b).update(
        {InventoryItem.unit: "cases"}, synchronize_session=False
    )
    shop.lot(shop.a, 1)
    a_map = shop.mapping(shop.a, "Navy Strength Gin")
    note = XeroCreditNote(
        org_id=shop.org.id,
        xero_credit_note_id=f"cn-{uuid4()}",
        xero_tenant_id="t",
        number="CN-2",
        status="AUTHORISED",
        total=Decimal("50"),
        date=TODAY,
        allocated_invoice_ids=[],
    )
    shop.db.add(note)
    shop.db.flush()
    line = XeroCreditNoteLine(
        org_id=shop.org.id,
        credit_note_id=note.id,
        line_key="cn-2",
        description="gin",
        quantity=Decimal("1"),
        line_amount=Decimal("50"),
        product_mapping_id=a_map.id,
    )
    shop.db.add(line)
    shop.db.commit()
    ret = sales_returns.record_return(
        shop.db, shop.org.id, None, condition="resaleable", quantity="1", received_on=TODAY, credit_note_line_id=line.id
    )
    shop.db.commit()
    assert ret.unit == "bottles"
    assert shop.db.get(InventoryItem, ret.resulting_lot_id).source_output_id == shop.a


# --- labels ----------------------------------------------------------------------------------


def test_labels_disambiguate_colliding_names_and_never_show_ids(shop):
    solo = shop.product("Limoncello", name="Limoncello 500ml")
    labels = output_labels(shop.db, shop.org.id)
    assert labels[str(shop.a)] == "Navy Strength – Gin 700ml"
    assert labels[str(shop.b)] == "Seasonal Batch – Gin 700ml"
    assert labels[str(solo)] == "Limoncello 500ml"
    for entry in product_outputs(shop.db, shop.org.id):
        assert not UUID_RE.findall(entry["label"])


# --- tastings and the forecast ---------------------------------------------------------------


def test_a_forecast_counts_each_sale_for_its_own_mappings_output(shop):
    from app.features.planning.forecast_service import sales_history

    shop.mapping(shop.a, "Navy Strength Gin")
    shop.mapping(shop.b, "Seasonal Gin")
    shop.invoice("Navy Strength Gin", "3", day=TODAY - timedelta(days=3))
    shop.invoice("Seasonal Gin", "7", day=TODAY - timedelta(days=3))
    history = sales_history(shop.db, shop.org.id, today=TODAY)
    totals = {k: sum(u for _, u in v) for k, v in history.by_output.items()}
    assert totals == {str(shop.a): Decimal(3), str(shop.b): Decimal(7)}


def test_a_tasting_line_links_only_to_bottles_of_the_same_product(shop):
    from app.features.tastings.services import tasting_service

    a_lot, b_lot = shop.lot(shop.a, 1), shop.lot(shop.b, 1)
    shop.mapping(shop.a, "Navy Strength Gin")
    invoice, line = shop.invoice("Navy Strength Gin", "1")
    allocation_id = uuid4()

    def link(lot):
        stock_line = SimpleNamespace(id=allocation_id, source_item_id=lot.id)
        return tasting_service._link_invoice_lines(
            shop.db,
            shop.org.id,
            None,
            {allocation_id: stock_line},
            {lot.id: lot},
            [(allocation_id, invoice.xero_invoice_id, line.xero_line_item_id)],
        )

    # B's bottles share A's name; the invoice line sells A, so they can't be linked to it.
    with pytest.raises(tasting_service.TastingError, match="That invoice line is for"):
        link(b_lot)
    shop.db.rollback()
    assert shop.qty(a_lot) == Decimal(10)


# --- the backfill migration ------------------------------------------------------------------


def test_backfill_fills_only_unambiguous_rows_and_reverses_exactly(db, monkeypatch):
    migration = importlib.import_module("app.core.db.migrations.versions.nameid_fifo_backfill_001")
    schema = "nameid_" + uuid4().hex
    with db.get_bind().connect() as connection:
        transaction = connection.begin()
        try:
            connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            connection.execute(text(f'SET LOCAL search_path TO "{schema}"'))
            for ddl in (
                "CREATE TABLE organisations(id uuid PRIMARY KEY)",
                "CREATE TABLE steps(id uuid PRIMARY KEY, org_id uuid, process_id uuid, position numeric,"
                " step_number int, outputs jsonb)",
                "CREATE TABLE product_mappings(id uuid PRIMARY KEY, org_id uuid, biz_e_product_name text,"
                " biz_e_source_output_id uuid)",
                "CREATE TABLE inventory_items(id uuid PRIMARY KEY, org_id uuid, name text, inventory_type text,"
                " source_output_id uuid, extra_data jsonb DEFAULT '{}', source_execution_step_id uuid)",
            ):
                connection.execute(text(ddl))
            ids = {k: uuid4() for k in ("org", "other", "solo", "gin_a", "gin_b", "theirs", "kept")}
            connection.execute(text("INSERT INTO organisations VALUES (:org), (:other)"), ids)

            def step(org, process, position, outputs):
                connection.execute(
                    text("INSERT INTO steps VALUES (:id, :org, :p, :pos, 1, CAST(:o AS jsonb))"),
                    {"id": uuid4(), "org": org, "p": process, "pos": position, "o": outputs},
                )

            p1, p2, p3, p4 = uuid4(), uuid4(), uuid4(), uuid4()
            step(ids["org"], p1, 1, json.dumps([{"id": str(uuid4()), "name": "Mash"}]))  # not the last step
            step(ids["org"], p1, 2, json.dumps([{"id": str(ids["solo"]), "name": " limoncello 500ML "}]))
            step(ids["org"], p2, 1, json.dumps([{"id": str(ids["gin_a"]), "name": "Gin 700ml"}]))
            step(ids["org"], p3, 1, json.dumps([{"id": str(ids["gin_b"]), "name": "Gin 700ml"}]))
            unfinished = uuid4()
            step(ids["org"], unfinished, 1, json.dumps([{"id": str(uuid4()), "name": "Intermediate spirit"}]))
            step(ids["org"], unfinished, 2, "null")
            # Only another org makes a Vodka: it must not count for ours.
            step(ids["other"], p4, 1, json.dumps([{"id": str(ids["theirs"]), "name": "Vodka"}]))

            rows = {
                k: uuid4()
                for k in (
                    *("m_solo", "m_gin", "m_vodka", "m_intermediate", "m_set", "m_lib"),
                    *("l_solo", "l_gin", "l_lib", "l_kept", "l_batch", "l_batch_lib"),
                )
            }
            rows["run"] = uuid4()
            connection.execute(
                text(
                    "INSERT INTO product_mappings VALUES"
                    " (:m_solo, :org, 'Limoncello 500ml', NULL),"
                    " (:m_gin, :org, 'Gin 700ml', NULL),"
                    " (:m_vodka, :org, 'Vodka', NULL),"
                    " (:m_intermediate, :org, 'Intermediate spirit', NULL),"
                    " (:m_set, :org, 'Gin 700ml', :gin_a),"
                    " (:m_lib, :org, 'Gin 700ml - Library stock', NULL)"
                ),
                {**rows, **ids},
            )
            connection.execute(
                text(
                    "INSERT INTO inventory_items VALUES"
                    " (:l_solo, :org, 'Limoncello 500ml', 'final_product', NULL, '{\"opening_stock\": true}', NULL),"
                    " (:l_gin, :org, 'Gin 700ml', 'final_product', NULL, '{}', NULL),"
                    " (:l_lib, :org, 'Limoncello 500ml', 'final_product', NULL, '{\"library_stock\": true}', NULL),"
                    " (:l_kept, :org, 'Gin 700ml', 'final_product', :kept, '{}', NULL),"
                    # A batch's bottles and the part-filled remainder it made alongside them.
                    " (:l_batch, :org, 'Gin 700ml', 'final_product', :gin_a, '{}', :run),"
                    " (:l_batch_lib, :org, 'Gin 700ml - Library stock', 'final_product', NULL,"
                    '  \'{"library_stock": true, "library_stock_of": "Gin 700ml"}\', :run)'
                ),
                {**rows, **ids},
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            def mapping(key):
                return connection.execute(
                    text("SELECT biz_e_source_output_id FROM product_mappings WHERE id = :id"), {"id": rows[key]}
                ).scalar()

            def lot(key):
                return connection.execute(
                    text("SELECT source_output_id FROM inventory_items WHERE id = :id"), {"id": rows[key]}
                ).scalar()

            migration.upgrade()
            assert mapping("m_solo") == ids["solo"] and lot("l_solo") == ids["solo"]
            assert mapping("m_gin") is None and lot("l_gin") is None  # two (three) Gin 700ml outputs
            assert mapping("m_vodka") is None  # only another org makes a Vodka
            assert mapping("m_intermediate") is None  # an earlier step's output, not a product
            assert lot("l_lib") is None  # library stock with no batch: nothing says whose it is
            # A batch's library stock is its own product, derived from the bottles' output, and
            # a mapping to it resolves through it.
            assert lot("l_batch_lib") == library_output_id(ids["gin_a"]) != ids["gin_a"]
            assert mapping("m_lib") == library_output_id(ids["gin_a"])
            assert mapping("m_set") == ids["gin_a"] and lot("l_kept") == ids["kept"]

            migration.downgrade()
            assert mapping("m_solo") is None and lot("l_solo") is None
            assert lot("l_batch_lib") is None and mapping("m_lib") is None
            assert lot("l_batch") == ids["gin_a"]  # made by its batch: never the backfill's
            assert mapping("m_set") == ids["gin_a"] and lot("l_kept") == ids["kept"]
        finally:
            transaction.rollback()


def test_the_migration_derives_library_identity_exactly_as_the_app_does():
    """A backfilled library lot and a newly made one of the same product must be one product."""
    from app.core.domain import library_stock

    migration = importlib.import_module("app.core.db.migrations.versions.nameid_fifo_backfill_001")
    assert migration._LIBRARY_STOCK_NAMESPACE == library_stock.LIBRARY_STOCK_NAMESPACE
