"""The input picker shows a contract customer's own finished goods, says why they can't go into this
batch, and doesn't let them be picked."""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import assert_clean_page, attach_probe, login_through_ui

pytestmark = pytest.mark.e2e
REASON = "Harbour Spirits Co. owns Navy Gin 700 mL, so only a batch for their order can use it."


def build(db, org_id):
    """Two lots of the same gin, one Harbour's, and a gift box batch for the producer and one for Harbour."""
    from app.core.db.models.inventory_item import InventoryType
    from app.core.db.repositories.execution_repo import ExecutionRepository
    from app.core.db.repositories.inventory_repo import InventoryRepository
    from app.core.db.repositories.process_repo import ProcessRepository
    from app.features.contract_manufacturing.models import (
        ContractCustomer,
        ContractOrder,
        ContractOrderExecution,
        ContractOrderLine,
    )
    from tests.factories import ExecutionFactory, ProcessFactory

    customer = ContractCustomer(org_id=org_id, name="Harbour Spirits Co.")
    db.add(customer)
    db.flush()

    def link(reference, execution_id):
        order = ContractOrder(
            org_id=org_id, customer_id=customer.id, reference=reference, due_date=date.today(), status="confirmed",
            duty_responsibility="producer_licensee", finished_goods_owner="customer",
        )  # fmt: skip
        db.add(order)
        db.flush()
        line = ContractOrderLine(
            org_id=org_id, order_id=order.id, product_name="Gin", quantity=60, unit="bottles", materials_source="mixed"
        )
        db.add(line)
        db.flush()
        db.add(ContractOrderExecution(org_id=org_id, order_id=order.id, line_id=line.id, execution_id=execution_id))

    gin = ProcessFactory(org_id=org_id, name="Navy Gin")
    theirs, ours = (ExecutionFactory(org_id=org_id, process_id=gin.id) for _ in range(2))
    link("HS-2001", theirs.id)
    lots = [
        InventoryRepository(db).create_inventory_item(
            org_id=org_id, name="Navy Gin 700 mL", quantity=quantity, unit="bottles",
            inventory_type=InventoryType.FINAL_PRODUCT.value, supplier_batch_number=code, source_execution_id=made.id,
        )
        for quantity, code, made in (("240", "NG-HS1", theirs), ("180", "NG-07", ours))
    ]  # fmt: skip
    box = ProcessFactory(org_id=org_id, name="Gin gift box")
    step = ProcessRepository(db).add_step(
        box.id, org_id, step_number=1, position=1000, name="Pack the box",
        inputs=[{"name": "Navy Gin 700 mL", "quantity": 12, "unit": "bottles", "expected_inventory_type": "final_product"}],
        outputs=[{"name": "Gin gift box", "quantity": 12, "unit": "boxes"}],
    )  # fmt: skip
    for_us, for_them = (ExecutionRepository(db).create_execution(org_id, box.id) for _ in range(2))
    link("HS-2002", for_them.id)
    db.commit()
    page = "/core/flows/batches/start?id={}&execution_id={}"
    return {
        "theirs": str(lots[0].id),
        "ours": str(lots[1].id),
        "for_us": page.format(box.id, for_us.id),
        "for_them": page.format(box.id, for_them.id),
        "new": f"/core/flows/batches/start?draft=1&id={box.id}&step_id={step.id}",
    }


@pytest.fixture()
def goods(fresh_user):
    from app.core.db import db_session
    from app.core.db.models.user import UserRole

    user = fresh_user(UserRole.ADMIN)
    return {**user, **build(db_session(), uuid.UUID(user["org_id"]))}


@pytest.mark.parametrize("width", [1440, 390])
def test_a_customers_goods_can_only_be_picked_for_their_own_batch(browser, app_url, goods, width):
    context = browser.new_context(base_url=app_url, ignore_https_errors=True, viewport={"width": width, "height": 900})
    page = context.new_page()
    attach_probe(page)
    login_through_ui(page, goods["email"], goods["password"])
    theirs, ours = (page.locator(f".exec-picker-card[data-inv-id='{goods[key]}']") for key in ("theirs", "ours"))
    confirm = page.locator("[data-action='confirm-input']")

    for address in (goods["for_us"], goods["new"]):  # a batch under way, and one not saved yet
        page.goto(address)
        expect(theirs).to_contain_text(REASON)
        expect(theirs).not_to_have_attribute("role", "button")
        theirs.click(position={"x": 20, "y": 14})
        expect(confirm).to_have_count(0)
        theirs.get_by_role("button", name="Details").click()  # still there to read
        expect(theirs).to_have_attribute("data-expanded", "true")
        expect(ours).not_to_contain_text("only a batch for")
        ours.click(position={"x": 20, "y": 14})
        expect(ours.locator("[data-action='confirm-input']")).to_be_visible()

    page.goto(goods["for_them"])
    expect(theirs).to_be_visible()
    expect(theirs).not_to_contain_text("only a batch for")
    theirs.click(position={"x": 20, "y": 14})
    expect(theirs.locator("[data-action='confirm-input']")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_clean_page(page)
    context.close()
