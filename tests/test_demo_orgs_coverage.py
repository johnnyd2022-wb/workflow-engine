"""DEMO-COVERAGE: the established demo has something to show for each feature docs/demo-script.md points at."""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import demo_orgs  # noqa: E402
import ui_shots  # noqa: E402

# What a prospect is shown, and a table that is empty when there is nothing to show.
SHOWN = {
    "stock": "inventory_items",
    "suppliers": "suppliers",
    "batches": "executions",
    "planner": "planning_demands",
    "sales matched to batches": "crm_sales_fifo_allocations",
    "sales tasks": "crm_tasks",
    "tastings": "tastings",
    "purchases": "purchase_documents",
    "biz-e invoices": "sales_invoice_items",
    "batch costs": "cost_flows",
    "lodged excise entries": "excise_lodgements",
    "duty free transfers": "cca_departures",
    "NP3 evidence": "compliance_records",
    "liquor licences": "liquor_licences",
    "stocktakes": "stocktakes",
    "contract orders": "contract_orders",
    "moves between sites": "site_stock_transfers",
    "holds": "lot_holds",
    "returns": "sales_returns",
    "recall drill": "recalls",
    "cases": "operational_cases",
    "a product that isn't alcohol": "compliance_not_alcohol_products",
}


@pytest.fixture
def demo_org(db):
    made = []
    run = uuid.uuid4().hex[:8]
    try:
        yield demo_orgs.build(
            db,
            "established",
            f"{demo_orgs.PREFIX}test {run}",
            f"demo-{run}@example.test",
            "pw-Test-123!",
            on_created=lambda org: made.append(org.id),
        )[0]
    finally:
        db.rollback()
        ui_shots.purge_seeded_orgs(db, made)


def _tables(db):
    return [
        name
        for (name,) in db.execute(
            text(
                "SELECT c.table_name FROM information_schema.columns c"
                " JOIN pg_tables p ON p.tablename = c.table_name AND p.schemaname = c.table_schema"
                " WHERE c.column_name = 'org_id' AND c.table_schema = 'public'"
            )
        )
    ]


def test_the_established_demo_shows_every_feature_in_the_script(db, demo_org):
    from app.core.db.models.site import Site
    from app.features.contract_manufacturing.models.orders import ContractCustomer
    from app.features.costing.models import CostFlow
    from app.features.crm.models.product_mapping import ProductMapping
    from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
    from app.features.crm.services.credited_sales import credited_sales
    from app.features.crm.services.sales_traceability_service import SalesTraceabilityService

    mine = {"org": demo_org.id}
    counts = {
        shown: db.execute(text(f'SELECT count(*) FROM "{table}" WHERE org_id = :org'), mine).scalar()  # noqa: S608
        for shown, table in SHOWN.items()
    }
    assert [shown for shown, count in counts.items() if not count] == []

    # A prospect must never see another producer's name, in any column of any table.
    named = [
        table
        for table in _tables(db)
        if db.execute(
            text(f"SELECT 1 FROM \"{table}\" t WHERE org_id = :org AND t::text ILIKE '%whistlebird%' LIMIT 1"),  # noqa: S608
            mine,
        ).scalar()
    ]
    assert named == []
    # Nor find the business listed as its own contract customer.
    customers = [name for (name,) in db.query(ContractCustomer.name).filter_by(org_id=demo_org.id)]
    assert customers and not [name for name in customers if name.startswith(demo_orgs.BRAND)]

    assert db.query(Site).filter_by(org_id=demo_org.id).count() == 2
    # Margins need a price on what was sold, a cost for the batch, and a product behind each sale.
    assert db.query(XeroInvoiceLineItem).filter_by(org_id=demo_org.id, line_amount=None).count() == 0
    assert db.query(CostFlow).filter_by(org_id=demo_org.id).count() > 10
    assert db.query(ProductMapping).filter_by(org_id=demo_org.id, biz_e_source_output_id=None).count() == 0
    # One credited sale is still waiting for somebody to say whether the goods went out.
    matching = SalesTraceabilityService(db)
    credited = credited_sales(matching, demo_org.id)
    assert [sale.credited for sale in credited.values() if sale.asks] == [1]
    # "Re-run matching", pressed in front of a prospect, works and has nothing left to take.
    again = matching.reconcile_org(demo_org.id)
    assert again["already_allocated"] > 10 and not again.get("allocated")
    assert again["credited_unanswered"] == 1
