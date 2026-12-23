"""Sales settings and batch matching when Xero sales carry an invoice item's code (SALES-NX-MAPPING).

Requests go into the Flask test client; ``shop`` fails the test if a Xero API client is ever built.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from playwright.sync_api import expect

from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from tests import test_sales_mapping_rules as rules
from tests.e2e import test_crm_contact_sync_ui as contact_sync_ui
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export

pytestmark = pytest.mark.e2e

db = rules.db
xero_calls = rules.xero_calls
shop = rules.shop
store = rules.store
sales_page = contact_sync_ui.sales_page
HOST = "https://crm.test"


@pytest.fixture
def client(store):
    return store.client


def _settings(page):
    page.goto(HOST + "/crm/configuration")
    page.locator(".sales-settings[aria-busy='false']").wait_for()


def test_a_suggested_code_is_checked_added_and_its_sales_take_stock(sales_page, store, db):
    rules._item(store, product={"product_mapping_id": str(store.mapping.id)})
    rules._xero_sale(db, store.org_id, 1, code="WG700", words="Gin, case of 6")
    page = sales_page
    _settings(page)
    row = page.locator("[data-ss-suggestion='WG700']")
    expect(row).to_contain_text(rules.PRODUCT)
    expect(row).to_contain_text("On 1 Xero invoice as “Gin, case of 6”")
    row.get_by_label("Bottles per Xero line, WG700").fill("6")
    row.get_by_role("button", name="Add WG700").click()
    expect(page.locator("[data-ss-suggestions]")).to_be_hidden()
    expect(page.locator("[data-ss-mappings]")).to_contain_text("Added WG700.")
    expect(page.locator(".ss-mapping", has_text="“WG700”").first).to_contain_text("6")

    SalesTraceabilityService(db).reconcile_org(store.org_id, source="xero")
    db.commit()
    assert rules._stock(db, store) == [Decimal("0"), Decimal("19")]


def test_a_product_on_an_item_is_turned_off_not_deleted_and_back_on(sales_page, store):
    rules._item(store, product={"product_mapping_id": str(store.mapping.id)})
    page = sales_page
    _settings(page)
    row = page.locator(".ss-mapping")
    row.get_by_role("button", name="Delete").click()
    dialog = page.get_by_role("dialog", name="Turn this mapping off?")
    expect(dialog).to_contain_text("Invoice items using it: WG700.")
    expect(dialog.get_by_role("button", name="Delete mapping")).to_be_hidden()
    dialog.get_by_role("button", name="Turn off", exact=True).click()
    expect(dialog).to_be_hidden()
    expect(row.locator(".ss-state")).to_have_text("Off")
    row.get_by_role("button", name="Turn on").click()
    expect(row.locator(".ss-state")).not_to_have_text("Off")


def test_batch_matching_says_which_products_a_line_could_be(sales_page, store, db):
    _lot, barrel = rules._second_product(db, store)
    first = rules._map(store, "GIN-A", store.mapping.biz_e_source_output_id)["product_mapping"]
    store.client.put(f"{rules.MAPPINGS}/{first['id']}", json={"is_active": False})
    rules._map(store, "GIN-A", barrel, name="Barrel Gin")
    db.query(rules.ProductMapping).filter(rules.ProductMapping.org_id == store.org_id).update({"is_active": True})
    db.commit()
    rules._xero_sale(db, store.org_id, code="GIN-A")
    sales_page.goto(HOST + "/crm/matching")
    row = sales_page.locator(".mt-row")
    expect(row).to_contain_text("Two mappings match")
    expect(row).to_contain_text("Barrel Gin")
    row.get_by_role("link", name="Check mappings").click()
    expect(sales_page.locator("#ss-mappings-title")).to_be_visible()
