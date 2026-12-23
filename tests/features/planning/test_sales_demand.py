"""Sales waiting for stock are production demand, and stay in step with it (S2S-PLAN-DEMAND)."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.execution import Execution, ExecutionStatus
from app.core.db.models.organisation import Organisation
from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.contract_manufacturing.models import ContractCustomer, ContractOrder, ContractOrderLine
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_fifo_allocation import SalesFifoAllocation
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_credit_note import XeroCreditNote
from app.features.crm.models.xero_credit_note_line import XeroCreditNoteLine
from app.features.crm.models.xero_invoice import XeroInvoice
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.planning import batch_service, demand_service
from app.features.planning.batch_models import PlanningBatch
from app.features.planning.models import PlanningDemand
from app.features.planning.replan import replan
from app.features.planning.sales_sync import WINDOW, sync_sales_demand
from tests.features.planning import test_demand_sources as sources

flask_app = sources.flask_app
base_demand_world = sources.base_demand_world
demand_world = sources.demand_world
demand_clients = sources.demand_clients
sales = sources.sales
TODAY = sources.TODAY
PRODUCT = "Navy Gin"


@pytest.fixture
def gin(db, demand_world):
    """The business's gin: a 250-bottle batch setting, sold as PRODUCT, live for a year."""
    org_id, output_id, _step = sources._setup(db, demand_world)
    sources._mapping(db, org_id, output_id, PRODUCT)
    db.get(Organisation, org_id).go_live_date = TODAY - timedelta(days=365)
    db.flush()
    return org_id, output_id


def _invoice(db, org_id, units, *, days_ago=3, status="AUTHORISED", product=PRODUCT, kind="ACCREC"):
    invoice = XeroInvoice(
        org_id=org_id,
        xero_invoice_id=f"inv-{uuid4()}",
        xero_tenant_id="t",
        invoice_type=kind,
        status=status,
        date=TODAY - timedelta(days=days_ago),
        total=Decimal(1),
    )
    db.add(invoice)
    db.flush()
    db.add(
        XeroInvoiceLineItem(
            org_id=org_id, invoice_id=invoice.id, xero_line_item_id="l1", description=product, quantity=Decimal(units)
        )
    )
    db.flush()
    return invoice


def _match(db, org_id, output_id, invoice, units):
    """The stock for this sale leaves a finished lot, as batch matching records it."""
    lot = sources._stock(db, org_id, output_id, units)
    InventoryRepository(db).consume_final_product_lot(org_id, lot.id, Decimal(units), reference="sale", commit=False)
    db.add(
        SalesFifoAllocation(
            org_id=org_id,
            xero_invoice_id=invoice.xero_invoice_id,
            xero_line_key="l1",
            inventory_item_id=lot.id,
            product_name=PRODUCT,
            quantity=Decimal(units),
            unit="bottles",
        )
    )
    db.flush()


def _sync(db, org_id):
    result = sync_sales_demand(db, org_id, today=TODAY)
    return [action.removeprefix("planning_demand_synced_") for action, _row in result["changes"]]


def _refresh(db, org_id):
    """What the planner does as it loads."""
    result = sync_sales_demand(db, org_id, today=TODAY)
    return result["events"] + replan(db, org_id, today=TODAY, trigger="page_load")


def _demand(db, org_id):
    return db.query(PlanningDemand).filter_by(org_id=org_id, source="sale").one_or_none()


def _batches(db, org_id, *statuses):
    rows = db.query(PlanningBatch).filter_by(org_id=org_id).order_by(PlanningBatch.batch_number).all()
    return [row for row in rows if not statuses or row.status in statuses]


def _start(db, org_id, batch, status=ExecutionStatus.IN_PROGRESS):
    from app.core.db.repositories.execution_repo import ExecutionRepository

    execution = ExecutionRepository(db).create_execution(org_id, batch.process_id, commit=False)
    execution.status = status
    batch.status, batch.execution_id = "started", execution.id
    db.flush()
    return db.get(Execution, execution.id)


def test_waiting_sales_of_a_product_are_one_demand_due_when_first_sold(db, gin):
    org_id, output_id = gin
    _invoice(db, org_id, 300, days_ago=9)
    _invoice(db, org_id, 200, days_ago=2, status="PAID")
    assert _sync(db, org_id) == ["created"]
    row = _demand(db, org_id)
    assert (row.source_output_id, row.quantity, row.unit) == (output_id, Decimal(500), "bottles")
    assert row.due_date == TODAY - timedelta(days=9)
    assert row.reference == "Sold, waiting for stock (2 invoices)"
    assert _sync(db, org_id) == [], "nothing changed, so nothing is written"


@pytest.mark.parametrize(
    "sale",
    [
        {"status": "DRAFT"},
        {"status": "VOIDED"},
        {"kind": "ACCPAY"},
        {"product": "Something never linked"},
        {"days_ago": WINDOW.days + 1},
    ],
)
def test_what_isnt_a_current_sale_of_a_linked_product_isnt_demand(db, gin, sale):
    org_id, _ = gin
    _invoice(db, org_id, 300, **sale)
    assert _sync(db, org_id) == []


def test_sales_before_go_live_and_with_no_go_live_date_arent_demand(db, gin):
    org_id, _ = gin
    org = db.get(Organisation, org_id)
    _invoice(db, org_id, 300, days_ago=9)
    org.go_live_date = TODAY - timedelta(days=8)
    db.flush()
    assert _sync(db, org_id) == []
    org.go_live_date = None
    db.flush()
    assert _sync(db, org_id) == []


def test_a_case_counts_its_bottles(db, gin):
    org_id, _ = gin
    db.query(ProductMapping).filter_by(org_id=org_id).one().units_per_line = 6
    _invoice(db, org_id, 50)
    _sync(db, org_id)
    assert _demand(db, org_id).quantity == Decimal(300)


def test_planning_it_makes_only_what_stock_doesnt_cover(db, gin):
    org_id, output_id = gin
    sources._stock(db, org_id, output_id, 100)
    _invoice(db, org_id, 300)
    _invoice(db, org_id, 200)
    _sync(db, org_id)
    rows, _ = batch_service.plan_demand(db, org_id, _demand(db, org_id).id, {}, today=TODAY)
    assert len(rows) == 2 and Decimal(rows[0].snapshot["shortfall_quantity"]) == 400


def test_a_typed_order_and_the_sales_compete_for_the_same_stock(db, gin):
    org_id, output_id = gin
    sources._stock(db, org_id, output_id, 250)
    _invoice(db, org_id, 250)
    order = sources._demand(db, org_id, output_id, 250, 5)
    _sync(db, org_id)
    rows, _ = batch_service.plan_demand(db, org_id, order.id, {}, today=TODAY)
    assert len(rows) == 1, "the sales were due first, so they take the stock"


def test_more_sales_grow_the_plan_and_filled_ones_clear_it(db, gin):
    org_id, output_id = gin
    first = _invoice(db, org_id, 250)
    _sync(db, org_id)
    batch_service.plan_demand(db, org_id, _demand(db, org_id).id, {}, today=TODAY)
    second = _invoice(db, org_id, 250)
    assert [event.kind for event in _refresh(db, org_id)] == ["added"]
    assert len(_batches(db, org_id, "blocked", "planned")) == 2

    _match(db, org_id, output_id, first, 250)
    second.status = "VOIDED"
    db.flush()
    events = _refresh(db, org_id)
    assert {(event.kind, event.reason) for event in events} == {("cancelled", "No sales are waiting for it any more")}
    assert len(events) == 2 and _batches(db, org_id, "blocked", "planned") == []
    assert _demand(db, org_id).status == "fulfilled"

    _invoice(db, org_id, 10)
    assert _sync(db, org_id) == ["reopened"]


def test_a_finished_batch_doesnt_hide_the_next_sales(db, gin):
    """The first 250 were made and sold. The next 250 sold need a batch of their own: the finished batch no
    longer counts, though it belongs to the same demand."""
    org_id, output_id = gin
    first = _invoice(db, org_id, 250)
    _sync(db, org_id)
    demand = _demand(db, org_id)
    (batch,), _ = batch_service.plan_demand(db, org_id, demand.id, {}, today=TODAY)
    execution = _start(db, org_id, batch)
    assert _refresh(db, org_id) == [], "a batch being made covers its sales"

    execution.status = ExecutionStatus.COMPLETED
    _match(db, org_id, output_id, first, 250)
    _invoice(db, org_id, 250)
    assert _refresh(db, org_id) == [], "nothing is planned by itself"
    rows, changed = batch_service.plan_demand(db, org_id, demand.id, {}, today=TODAY)
    assert changed and [row.quantity for row in rows] == [Decimal(250)] and rows[0].id != batch.id


def test_a_batch_still_being_made_is_supply_after_its_sales_are_filled(db, gin):
    from app.features.planning.stock import planned_output

    org_id, output_id = gin
    invoice = _invoice(db, org_id, 250)
    _sync(db, org_id)
    (batch,), _ = batch_service.plan_demand(db, org_id, _demand(db, org_id).id, {}, today=TODAY)
    _start(db, org_id, batch)
    _match(db, org_id, output_id, invoice, 250)
    _refresh(db, org_id)
    assert _demand(db, org_id).status == "fulfilled" and _batches(db, org_id, "started") == [batch]
    supply = planned_output(db, org_id, output_id, "bottles", None, None, today=TODAY)
    assert [row.quantity for row in supply] == [Decimal(250)]


def test_a_cancelled_demand_returns_only_when_more_is_sold(db, gin):
    org_id, output_id = gin
    first = _invoice(db, org_id, 300)
    second = _invoice(db, org_id, 200)
    _sync(db, org_id)
    demand_service.cancel_demand(db, org_id, _demand(db, org_id).id)
    assert _sync(db, org_id) == [] and _demand(db, org_id).status == "cancelled"
    _match(db, org_id, output_id, first, 300)
    assert _sync(db, org_id) == [], "fewer waiting is no reason to ask again"
    _invoice(db, org_id, 50)
    assert _sync(db, org_id) == ["reopened"]
    assert second.status == "AUTHORISED" and _demand(db, org_id).quantity == Decimal(50), "only the new sale"


def test_dismissed_sales_dont_come_back_with_the_next_one(db, gin):
    """Cancelling says these sales need no batch. A later sale asks for itself alone, and is due from its date."""
    org_id, _ = gin
    _invoice(db, org_id, 300, days_ago=20)
    _sync(db, org_id)
    demand_service.cancel_demand(db, org_id, _demand(db, org_id).id)
    _invoice(db, org_id, 50, days_ago=1)
    assert _sync(db, org_id) == ["reopened"]
    row = _demand(db, org_id)
    assert (row.quantity, row.due_date) == (Decimal(50), TODAY - timedelta(days=1))
    assert row.reference == "Sold, waiting for stock (1 invoice)"
    demand_service.cancel_demand(db, org_id, row.id)
    assert _sync(db, org_id) == [] and row.status == "cancelled", "both cancellations hold"


def _credit(db, org_id, invoices, units, *, status="AUTHORISED", linked=True, pack=1):
    note = XeroCreditNote(
        org_id=org_id,
        xero_credit_note_id=f"cn-{uuid4()}",
        xero_tenant_id="t",
        status=status,
        date=TODAY,
        total=Decimal(1),
        allocated_invoice_ids=[invoice.xero_invoice_id for invoice in invoices],
    )
    db.add(note)
    db.flush()
    line = XeroCreditNoteLine(
        org_id=org_id,
        credit_note_id=note.id,
        line_key="c1",
        quantity=Decimal(units),
        units_per_line=pack,
        product_mapping_id=db.query(ProductMapping).filter_by(org_id=org_id).one().id if linked else None,
    )
    db.add(line)
    db.flush()
    return line


@pytest.mark.parametrize(
    ("credit", "waiting"),
    [
        ({"units": 300}, None),
        ({"units": 100}, 200),
        ({"units": 20, "pack": 6}, 180),
        ({"units": 900}, None),
        ({"units": 300, "status": "VOIDED"}, 300),
        ({"units": 300, "linked": False}, 300),
    ],
)
def test_credited_sales_dont_ask_for_a_batch(db, gin, credit, waiting):
    org_id, _ = gin
    invoice = _invoice(db, org_id, 300)
    _credit(db, org_id, [invoice], **credit)
    _sync(db, org_id)
    row = _demand(db, org_id)
    assert (row.quantity if row else None) == waiting


def test_a_credit_after_planning_takes_the_batches_off(db, gin):
    org_id, _ = gin
    invoice = _invoice(db, org_id, 500)
    other = _invoice(db, org_id, 100)
    _sync(db, org_id)
    batch_service.plan_demand(db, org_id, _demand(db, org_id).id, {}, today=TODAY)
    assert len(_batches(db, org_id, "blocked", "planned")) == 3
    _credit(db, org_id, [invoice], 500)
    _refresh(db, org_id)
    assert _demand(db, org_id).quantity == Decimal(100), "the other customer's sale still waits"
    assert len(_batches(db, org_id, "blocked", "planned")) == 1 and other.status == "AUTHORISED"


def test_a_credit_applied_to_no_invoice_or_to_goods_that_came_back_cancels_no_wait(db, gin):
    from app.features.crm.models.sales_return import SalesReturn

    org_id, _ = gin
    invoice = _invoice(db, org_id, 300)
    _credit(db, org_id, [], 300)
    line = _credit(db, org_id, [invoice], 100)
    db.add(
        SalesReturn(
            org_id=org_id,
            credit_note_line_id=line.id,
            product_name=PRODUCT,
            quantity=Decimal(100),
            unit="bottles",
            condition="resaleable",
            received_on=TODAY,
            resulting_lot_id=sources._stock(db, org_id, gin[1], 1).id,
        )
    )
    db.flush()
    _sync(db, org_id)
    assert _demand(db, org_id).quantity == Decimal(300), "what came back had been delivered"


def _contract(db, org_id, output_id, *, contact, status="confirmed"):
    customer = ContractCustomer(org_id=org_id, name=f"Harbour {uuid4()}", crm_contact_id=contact)
    db.add(customer)
    db.flush()
    order = ContractOrder(
        org_id=org_id,
        customer_id=customer.id,
        reference=f"HS-{uuid4().hex[:6]}",
        due_date=TODAY + timedelta(days=9),
        status=status,
        duty_responsibility="producer_licensee",
    )
    db.add(order)
    db.flush()
    db.add(
        ContractOrderLine(
            org_id=org_id,
            order_id=order.id,
            product_name=PRODUCT,
            quantity=Decimal(300),
            unit="bottles",
            materials_source="producer",
            source_output_id=output_id,
        )
    )
    db.flush()


def _contact(db, org_id):
    contact = XeroContact(org_id=org_id, xero_contact_id=f"ct-{uuid4()}", xero_tenant_id="t", name="Harbour Spirits")
    db.add(contact)
    db.flush()
    return contact


@pytest.mark.parametrize("by", ["contact_id", "xero_contact_id"])
def test_an_invoice_for_contract_goods_isnt_counted_beside_the_order(db, gin, by):
    org_id, output_id = gin
    contact = _contact(db, org_id)
    _contract(db, org_id, output_id, contact=contact.id)
    invoice = _invoice(db, org_id, 300)
    setattr(invoice, by, contact.id if by == "contact_id" else contact.xero_contact_id)
    db.flush()
    assert _sync(db, org_id) == []


def test_only_that_customer_and_product_on_a_live_order_are_left_out(db, gin):
    """A draft or cancelled order, another product's order and a same-named customer change nothing."""
    org_id, output_id = gin
    contact, namesake = _contact(db, org_id), _contact(db, org_id)
    _contract(db, org_id, output_id, contact=contact.id, status="cancelled")
    _contract(db, org_id, output_id, contact=contact.id, status="draft")
    _contract(db, org_id, uuid4(), contact=contact.id)
    _contract(db, org_id, output_id, contact=None)
    for customer in (contact, namesake):
        _invoice(db, org_id, 100).contact_id = customer.id
    db.flush()
    _sync(db, org_id)
    assert _demand(db, org_id).quantity == Decimal(200)


def test_stock_cover_counts_waiting_sales_as_ordered(db, gin, sales):
    org_id, output_id = gin
    sales({org_id: [sources._sale(7 * k + 1, 10) for k in range(12)]}, {org_id: TODAY - timedelta(days=90)})
    sources._stock(db, org_id, output_id, 100)
    _invoice(db, org_id, 60)
    _sync(db, org_id)
    (row,) = sources._cover(db, org_id)["products"]
    assert Decimal(row["ordered"]) == 60


def test_another_business_never_sees_or_makes_demand_from_these_sales(db, gin, demand_world):
    org_id, _ = gin
    other = demand_world[1]
    db.get(Organisation, other).go_live_date = TODAY - timedelta(days=365)
    _invoice(db, org_id, 300)
    assert _sync(db, other) == [] and _demand(db, other) is None
    assert _demand(db, org_id) is None, "one business's refresh writes nothing for another"


def test_the_planner_page_brings_sales_in_and_says_nothing_about_who_bought(db, demand_clients):
    client, org_id, output_id = demand_clients[0]
    auditor = demand_clients[2][0]
    sources._mapping(db, org_id, output_id, PRODUCT)
    db.get(Organisation, org_id).go_live_date = TODAY - timedelta(days=30)
    invoice = _invoice(db, org_id, 300)
    invoice.contact = "Private Buyer"
    db.commit()
    try:
        assert client.post("/api/core/planner/replan").status_code == 200
        body = client.get("/api/core/planner/demands")
        (row,) = body.get_json()["demands"]
        assert (row["source"], row["reference"]) == ("sale", "Sold, waiting for stock (1 invoice)")
        assert Decimal(row["quantity"]) == 300
        assert "Private Buyer" not in body.get_data(as_text=True)
        audit = db.query(AuditLog).filter_by(org_id=org_id, action="planning_demand_synced_created").one()
        assert str(audit.entity_id) == row["id"] and audit.user_id is not None
        assert auditor.post("/api/core/planner/replan").status_code == 403
    finally:
        db.rollback()
        for model in (XeroInvoiceLineItem, XeroInvoice, ProductMapping):
            db.query(model).filter_by(org_id=org_id).delete()
        db.commit()
