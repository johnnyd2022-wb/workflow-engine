"""What a Production user reads in the three places activity history shows: Home, the sourcemap's
Activity tab and a stock item's Audit history. The sale is a stock movement they may see; who bought it
and on which invoice they may not."""

import re
from uuid import UUID

import pytest
from playwright.sync_api import expect

from app.core.db import db_session
from app.core.db.models.user import UserRole
from app.core.db.repositories.inventory_repo import InventoryRepository
from tests.e2e.conftest import assert_clean_page, attach_probe, login_through_ui
from tests.product_outputs import link_product

pytestmark = pytest.mark.e2e

PRODUCT = "Shoreline Gin 700ml"
CUSTOMER = "Harbour Bottle Store"
INVOICE = "INV-0042"


def _sell_three(org_id: UUID) -> None:
    """One finished batch and a sale of 3 from it, with the context the Xero sync records."""
    db = db_session()
    repo = InventoryRepository(db)
    repo.create_inventory_item(
        org_id, name=PRODUCT, quantity="10", unit="each", inventory_type="final_product", extra_data={"batch_number": 7}
    )
    repo.consume_final_product_fifo(
        org_id,
        link_product(db, org_id, PRODUCT),
        "3",
        reference="xero:invoice:line",
        sale_context={
            "product_name": PRODUCT,
            "action": "sale",
            "quantity_sold": "3",
            "invoice_number": INVOICE,
            "customer_name": CUSTOMER,
        },
    )
    db.commit()


def test_production_reads_the_stock_movement_but_not_who_bought_it(browser, app_url, fresh_user):
    user = fresh_user(UserRole.PRODUCTION)
    _sell_three(UUID(user["org_id"]))
    context = browser.new_context(base_url=app_url, ignore_https_errors=True)
    page = context.new_page()
    attach_probe(page)

    def shows_the_sale_without_the_buyer(region):
        expect(region).to_contain_text(f"Sold 3 × {PRODUCT} (batch 7)", timeout=10000)
        expect(region).not_to_contain_text(CUSTOMER)
        expect(region).not_to_contain_text(INVOICE)

    try:
        login_through_ui(page, user["email"], user["password"])
        shows_the_sale_without_the_buyer(page.locator("body"))

        page.goto("/core/sourcemap")
        page.get_by_role("tab", name="Activity").click()
        shows_the_sale_without_the_buyer(page.locator(".sm-act-feed"))

        page.goto("/core/inventory/view")
        row = page.get_by_role("row", name=re.compile(PRODUCT))
        row.get_by_role("button", name=PRODUCT).click()
        shows_the_sale_without_the_buyer(page.get_by_role("dialog", name=PRODUCT).locator(".inv-audit-timeline"))
        assert_clean_page(page)
    finally:
        context.close()
