"""CRM/Xero sales allocation to labelled final-product inventory."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.db import db_session
from app.core.db.models.entity_event import EntityEvent
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.inventory_movement import InventoryMovement
from app.core.db.models.organisation import Organisation
from app.core.db.models.task_board_lane import TaskBoardLane  # noqa: F401 - registers CRM task FK target metadata
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.core.db.repositories.organisation_repo import OrganisationRepository
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.sales_traceability_config import SalesTraceabilityConfig
from app.features.crm.models.xero_contact import XeroContact  # noqa: F401 - registers invoice FK target metadata
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from tests.dag_traversal_helpers import clear_org_synthetic_data
from tests.product_outputs import link_product


@pytest.fixture
def db():
    session = db_session()
    try:
        yield session
    finally:
        session.close()
        db_session.remove()


@pytest.fixture
def sales_org(db):
    org = OrganisationRepository(db).create_org(f"Sales FIFO Test Org {uuid4()}")
    db.commit()
    yield org

    # The allocation table deliberately protects its referenced inventory batches, so
    # remove the test's durable audit trail before its source rows during teardown.
    db.rollback()
    db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == org.id).delete(synchronize_session=False)
    db.query(InventoryMovement).filter(InventoryMovement.org_id == org.id).delete(synchronize_session=False)
    db.query(EntityEvent).filter(EntityEvent.org_id == org.id).delete(synchronize_session=False)
    db.query(InventoryItem).filter(InventoryItem.org_id == org.id).delete(synchronize_session=False)
    db.query(XeroInvoiceLineItem).filter(XeroInvoiceLineItem.org_id == org.id).delete(synchronize_session=False)
    db.query(XeroInvoice).filter(XeroInvoice.org_id == org.id).delete(synchronize_session=False)
    db.query(ProductMapping).filter(ProductMapping.org_id == org.id).delete(synchronize_session=False)
    db.commit()
    clear_org_synthetic_data(db, org.id)
    db.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
    db.commit()


def _add_sale(db, org_id, *, invoice_id: str, description: str, quantity: str, status: str = "AUTHORISED"):
    invoice = XeroInvoice(
        org_id=org_id,
        xero_invoice_id=invoice_id,
        xero_tenant_id="test-tenant",
        invoice_type="ACCREC",
        status=status,
        date=date(2026, 9, 1),
    )
    db.add(invoice)
    db.flush()
    db.add(
        XeroInvoiceLineItem(
            org_id=org_id,
            invoice_id=invoice.id,
            xero_line_item_id=f"{invoice_id}-line-1",
            description=description,
            quantity=Decimal(quantity),
        )
    )
    db.commit()
    return invoice


def _add_mapping(db, org_id, *, product: str, pattern: str, match_type: str = "exact"):
    mapping = ProductMapping(
        org_id=org_id,
        biz_e_product_name=product,
        biz_e_source_output_id=link_product(db, org_id, product),
        xero_description_pattern=pattern,
        match_type=match_type,
    )
    db.add(mapping)
    db.commit()
    return mapping


def _stock_by_batch(db, org_id):
    return {
        item.extra_data["batch_number"]: item.quantity
        for item in db.query(InventoryItem).filter(InventoryItem.org_id == org_id).all()
    }


def test_reconcile_allocates_oldest_batches_idempotently_and_reverses_voided_sale(db, sales_org):
    product = "Wildflower - final product"
    inventory = InventoryRepository(db)
    for batch_number in (1, 2):
        inventory.create_inventory_item(
            sales_org.id,
            name=product,
            quantity="500",
            unit="units",
            inventory_type="final_product",
            extra_data={"batch_number": batch_number},
        )
    _add_mapping(db, sales_org.id, product=product, pattern="Wildflower gin 700ml")
    invoice = _add_sale(
        db,
        sales_org.id,
        invoice_id="xero-sale-1",
        description="Wildflower gin 700ml",
        quantity="600",
    )

    first = SalesTraceabilityService(db).reconcile_org(sales_org.id)
    assert first["allocated"] == 1
    assert _stock_by_batch(db, sales_org.id) == {1: Decimal("0.0000"), 2: Decimal("400.0000")}
    allocations = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == sales_org.id).all()
    assert sorted(allocation.quantity for allocation in allocations) == [Decimal("100.0000"), Decimal("500.0000")]

    second = SalesTraceabilityService(db).reconcile_org(sales_org.id)
    assert second["already_allocated"] == 1
    assert db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == sales_org.id).count() == 2
    assert _stock_by_batch(db, sales_org.id) == {1: Decimal("0.0000"), 2: Decimal("400.0000")}

    invoice.status = "VOIDED"
    db.commit()
    reversed_summary = SalesTraceabilityService(db).reconcile_org(sales_org.id)
    assert reversed_summary["reversed"] == 2
    assert db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == sales_org.id).count() == 0
    assert _stock_by_batch(db, sales_org.id) == {1: Decimal("500.0000"), 2: Decimal("500.0000")}


def test_invoice_trace_items_include_all_allocated_lots_and_are_tenant_scoped(db, sales_org):
    from flask import Flask, g

    from app.features.crm.routes.api_routes import get_invoice_trace_items

    product = "Invoice trace stock"
    inventory = InventoryRepository(db)
    lots = [
        inventory.create_inventory_item(
            sales_org.id,
            name=product,
            quantity="2",
            unit="units",
            inventory_type="final_product",
            extra_data={"batch_number": number},
        )
        for number in (1, 2)
    ]
    _add_mapping(db, sales_org.id, product=product, pattern=product)
    _add_sale(db, sales_org.id, invoice_id="trace-invoice", description=product, quantity="3")
    SalesTraceabilityService(db).reconcile_org(sales_org.id)

    app = Flask(__name__)
    with app.test_request_context("/api/crm/invoices/trace-invoice/trace-items"):
        g.org_id = str(sales_org.id)
        response, status = get_invoice_trace_items.__wrapped__("trace-invoice")
        assert status == 200
        assert response.get_json()["inventory_item_ids"] == sorted(str(item.id) for item in lots)

        g.org_id = str(uuid4())
        _, status = get_invoice_trace_items.__wrapped__("trace-invoice")
        assert status == 404


def test_unmatched_queue_accounts_for_earlier_pending_sales(db, sales_org):
    product = "Queue stock - final product"
    InventoryRepository(db).create_inventory_item(
        sales_org.id,
        name=product,
        quantity="5",
        unit="units",
        inventory_type="final_product",
    )
    _add_mapping(db, sales_org.id, product=product, pattern="Queue stock")
    _add_sale(db, sales_org.id, invoice_id="queue-first", description="Queue stock", quantity="3")
    _add_sale(db, sales_org.id, invoice_id="queue-second", description="Queue stock", quantity="3")

    unmatched = SalesTraceabilityService(db).review_queue(sales_org.id)["unmatched"]

    assert len(unmatched) == 2
    assert unmatched[0]["invoice_id"] == "queue-first"
    assert unmatched[0]["reason"] == "awaiting_replay"
    assert unmatched[1]["invoice_id"] == "queue-second"
    assert unmatched[1]["reason"] == "no_stock"
    assert unmatched[1]["available"] == "2"


def test_unmatched_queue_names_partial_batch_allocation(db, sales_org):
    product = "Partially matched final product"
    InventoryRepository(db).create_inventory_item(
        sales_org.id, name=product, quantity="5", unit="units", inventory_type="final_product"
    )
    _add_mapping(db, sales_org.id, product=product, pattern="Partially matched")
    _add_sale(db, sales_org.id, invoice_id="partial-line", description="Partially matched", quantity="3")
    assert SalesTraceabilityService(db).reconcile_org(sales_org.id)["allocated"] == 1
    allocation = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == sales_org.id).one()
    allocation.quantity = Decimal("2")
    db.flush()

    unmatched = SalesTraceabilityService(db).review_queue(sales_org.id)["unmatched"]

    assert len(unmatched) == 1
    assert unmatched[0]["reason"] == "allocation_mismatch"
    assert unmatched[0]["available"] == "2"


def test_reconcile_leaves_unmapped_and_insufficient_sales_unchanged(db, sales_org):
    product = "Solstice - final product"
    InventoryRepository(db).create_inventory_item(
        sales_org.id,
        name=product,
        quantity="100",
        unit="units",
        inventory_type="final_product",
        extra_data={"batch_number": 1},
    )
    _add_mapping(db, sales_org.id, product=product, pattern="Solstice gin 700ml")
    _add_sale(
        db,
        sales_org.id,
        invoice_id="xero-unmapped",
        description="Different product",
        quantity="5",
    )
    _add_sale(
        db,
        sales_org.id,
        invoice_id="xero-short-stock",
        description="Solstice gin 700ml",
        quantity="101",
    )

    summary = SalesTraceabilityService(db).reconcile_org(sales_org.id)
    assert summary["unmapped"] == 1
    assert summary["insufficient_stock"] == 1
    assert _stock_by_batch(db, sales_org.id) == {1: Decimal("100.0000")}
    assert db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == sales_org.id).count() == 0


def test_reconcile_accepts_a_unique_contains_mapping_when_exact_only_is_disabled(db, sales_org):
    product = "Wildflower - final product"
    InventoryRepository(db).create_inventory_item(
        sales_org.id,
        name=product,
        quantity="10",
        unit="units",
        inventory_type="final_product",
        extra_data={"batch_number": 1},
    )
    _add_mapping(db, sales_org.id, product=product, pattern="Wildflower", match_type="contains")
    db.add(SalesTraceabilityConfig(org_id=sales_org.id, matching_strategy="fifo", strict_mapping=False))
    db.commit()
    _add_sale(
        db,
        sales_org.id,
        invoice_id="xero-wildflower-trade",
        description="Whistlebird Gin 44% - Wildflower - 700ml trade (WBWF02)",
        quantity="2",
    )

    summary = SalesTraceabilityService(db).reconcile_org(sales_org.id)
    assert summary["allocated"] == 1
    assert _stock_by_batch(db, sales_org.id) == {1: Decimal("8.0000")}


@pytest.mark.parametrize(
    ("pattern", "description"),
    [
        ("Wildflower", "Whistlebird Gin 44% - wildflower - 700ml trade"),
        ("wildflower", "Whistlebird Gin 44% - WILDFLOWER - 700ml trade"),
        ("WiLdFlOwEr", "Whistlebird Gin 44% - Wildflower - 700ml trade"),
    ],
)
def test_reconcile_contains_mapping_ignores_letter_case(db, sales_org, pattern, description):
    product = "Wildflower - final product"
    InventoryRepository(db).create_inventory_item(
        sales_org.id,
        name=product,
        quantity="10",
        unit="units",
        inventory_type="final_product",
        extra_data={"batch_number": 1},
    )
    _add_mapping(db, sales_org.id, product=product, pattern=pattern, match_type="contains")
    db.add(SalesTraceabilityConfig(org_id=sales_org.id, matching_strategy="fifo", strict_mapping=False))
    db.commit()
    _add_sale(db, sales_org.id, invoice_id="xero-case-variant", description=description, quantity="2")

    summary = SalesTraceabilityService(db).reconcile_org(sales_org.id)

    assert summary["allocated"] == 1
    assert _stock_by_batch(db, sales_org.id) == {1: Decimal("8.0000")}


def test_reconcile_counts_a_paid_line_and_its_free_promo_line_as_one_combined_quantity(db, sales_org):
    """Xero records "11 + 1" as a paid line (11) plus a $0 promo line (1); together they take 12."""
    product = "Rosella - final product"
    InventoryRepository(db).create_inventory_item(
        sales_org.id,
        name=product,
        quantity="20",
        unit="units",
        inventory_type="final_product",
        extra_data={"batch_number": 1},
    )
    _add_mapping(db, sales_org.id, product=product, pattern="Rosella", match_type="contains")
    db.add(SalesTraceabilityConfig(org_id=sales_org.id, matching_strategy="fifo", strict_mapping=False))
    invoice = XeroInvoice(
        org_id=sales_org.id,
        xero_invoice_id="xero-rosella-deal",
        xero_tenant_id="test-tenant",
        invoice_type="ACCREC",
        status="PAID",
        date=date(2026, 4, 7),
    )
    db.add(invoice)
    db.flush()
    for position, (description, quantity) in enumerate(
        [
            ("Whistlebird Rosella 700ml - x1", "11"),
            ("Whistlebird Rosella 700ml - x1 (11 + 1 deal)", "1"),
            ("SAMPLE", "4"),
        ],
        start=1,
    ):
        db.add(
            XeroInvoiceLineItem(
                org_id=sales_org.id,
                invoice_id=invoice.id,
                xero_line_item_id=f"xero-rosella-deal-line-{position}",
                description=description,
                quantity=Decimal(quantity),
            )
        )
    db.commit()

    summary = SalesTraceabilityService(db).reconcile_org(sales_org.id)

    assert summary["allocated"] == 2
    assert summary["unmapped"] == 1, "the generic SAMPLE minis stay outside product FIFO"
    assert _stock_by_batch(db, sales_org.id) == {1: Decimal("8.0000")}


def test_reconcile_prefers_an_exact_mapping_over_a_broad_contains_mapping(db, sales_org):
    product = "Wildflower - final product"
    InventoryRepository(db).create_inventory_item(
        sales_org.id,
        name=product,
        quantity="10",
        unit="units",
        inventory_type="final_product",
        extra_data={"batch_number": 1},
    )
    exact_mapping = _add_mapping(db, sales_org.id, product=product, pattern="Whistlebird Wildflower 700ml")
    _add_mapping(db, sales_org.id, product=product, pattern="Wildflower", match_type="contains")
    db.add(SalesTraceabilityConfig(org_id=sales_org.id, matching_strategy="fifo", strict_mapping=False))
    db.commit()
    _add_sale(
        db,
        sales_org.id,
        invoice_id="xero-wildflower-exact",
        description="Whistlebird Wildflower 700ml",
        quantity="2",
    )

    summary = SalesTraceabilityService(db).reconcile_org(sales_org.id)

    allocation = db.query(SalesFifoAllocation).filter(SalesFifoAllocation.org_id == sales_org.id).one()
    assert summary["allocated"] == 1
    assert allocation.product_mapping_id == exact_mapping.id
    assert _stock_by_batch(db, sales_org.id) == {1: Decimal("8.0000")}


def test_reviewed_mappings_are_created_together_in_one_save(db, sales_org):
    from app.features.crm.services.crm_service import CRMService

    saved = CRMService(db).create_mappings(
        sales_org.id,
        [
            {
                "biz_e_product_name": "Wildflower - final product",
                "xero_description_pattern": "Wildflower",
                "match_type": "contains",
            },
            {
                "biz_e_product_name": "Solstice - final product",
                "xero_description_pattern": "Solstice",
                "match_type": "contains",
            },
        ],
        user_id=None,
    )

    assert [mapping["xero_description_pattern"] for mapping in saved] == ["Wildflower", "Solstice"]
    assert db.query(ProductMapping).filter(ProductMapping.org_id == sales_org.id).count() == 2


def test_reviewed_mappings_reject_case_insensitive_duplicates(db, sales_org):
    from app.features.crm.services.crm_service import CRMService

    _add_mapping(
        db,
        sales_org.id,
        product="Wildflower - final product",
        pattern="Whistlebird Gin 44% - Wildflower - 700ml",
    )

    with pytest.raises(ValueError, match="already exists"):
        CRMService(db).create_mappings(
            sales_org.id,
            [
                {
                    "biz_e_product_name": "Wildflower - final product",
                    "xero_description_pattern": "Whistlebird Gin 44% - WIldflower - 700ml",
                    "match_type": "exact",
                }
            ],
            user_id=None,
        )


def test_invoice_sync_returns_fifo_reconciliation_summary(db, sales_org, monkeypatch):
    """The manual Xero sync response must expose allocation work to the operator."""
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
    from app.features.crm.services.xero_sync_service import XeroSyncService

    monkeypatch.setattr(
        SalesTraceabilityService,
        "reconcile_org",
        lambda _self, _org_id, *, sync_job_id=None, source=None, commit=False: {
            "allocated": 2,
            "unmapped": 1,
            "insufficient_stock": 3,
        },
    )
    api = SimpleNamespace(get_all_invoices=lambda **_kwargs: [])

    result = XeroSyncService(db)._sync_invoices(api, sales_org.id, "test-tenant", incremental=True)

    assert result.sales_allocated == 2
    assert result.sales_unmapped == 1
    assert result.sales_insufficient_stock == 3
