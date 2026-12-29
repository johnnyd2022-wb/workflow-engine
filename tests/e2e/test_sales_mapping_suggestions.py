"""Sales settings and batch matching when Xero sales carry an invoice item's code (SALES-NX-MAPPING).

Requests go into the Flask test client; ``shop`` fails the test if a Xero API client is ever built.
"""

from __future__ import annotations

import os
from decimal import Decimal

import pytest
from playwright.sync_api import expect

from app.core.db.repositories.inventory_repo import InventoryRepository
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.services.sales_traceability_service import SalesTraceabilityService
from tests import test_sales_mapping_rules as rules
from tests.e2e import test_crm_contact_sync_ui as contact_sync_ui
from tests.product_outputs import link_product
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


@pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])
def test_an_edit_from_an_old_page_keeps_what_somebody_else_saved(sales_page, store, size):
    """Bea has the item open while Ari changes its price, twice."""
    item = rules._item(store, product={"product_mapping_id": str(store.mapping.id)})
    page = sales_page
    page.set_viewport_size({"width": size[0], "height": size[1]})

    def ari(price):
        saved = store.client.patch(f"/api/crm/invoice-items/{item['id']}", json={"unit_price": price})
        assert saved.status_code == 200

    def now():
        return store.client.get("/api/crm/invoice-items").get_json()["items"][0]

    _settings(page)
    edit = page.get_by_role("button", name="Edit WG700")
    dialog = page.get_by_role("dialog", name="Edit WG700")
    save, said = dialog.get_by_role("button", name="Save changes"), dialog.get_by_role("alert")
    price = dialog.get_by_label("Unit price")
    edit.click()
    ari("50")
    dialog.get_by_label("Description").fill("Gin 700ml")
    save.click()
    expect(said).to_contain_text("Someone changed the price while you had it open. Nothing was saved.")
    expect(price).to_have_value("50.00")
    save.click()
    expect(dialog).to_be_hidden()
    assert (now()["description"], now()["unit_price"]) == ("Gin 700ml", "50.00")

    edit.click()
    ari("55")
    price.fill("48")
    save.click()
    if shots := os.environ.get("ITEM_SHOTS"):
        page.wait_for_timeout(1200)
        for theme in ("light", "dark"):
            page.evaluate("theme => document.documentElement.setAttribute('data-spa-theme', theme)", theme)
            page.wait_for_timeout(300)
            page.screenshot(path=f"{shots}-{size[0]}-{theme}.png")
    expect(said).to_contain_text("Their price is $55.00. Save again to use your price, or cancel to keep theirs.")
    expect(said).to_be_in_viewport()
    expect(price).to_have_value("48")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    assert now()["unit_price"] == "55.00"

    dialog.get_by_role("button", name="Cancel").click()
    edit.click()
    expect(price).to_have_value("55.00")  # theirs, without loading the page again
    price.fill("48")
    save.click()
    expect(dialog).to_be_hidden()
    assert now()["unit_price"] == "48.00"


@pytest.mark.parametrize("theirs", ["the same product", "it, then another", "another, and it by the case"])
def test_the_product_shown_after_a_conflict_is_the_one_sent(sales_page, store, db, theirs):
    """Codex on !1098: both pick a final product nobody has set up. The form said "No product" and still sent it."""
    InventoryRepository(db).create_inventory_item(
        store.org_id, name="Kawakawa Gin", quantity="4", unit="units", inventory_type="final_product"
    )
    output_id = link_product(db, store.org_id, "Kawakawa Gin")
    db.commit()
    item = rules._item(store)
    page = sales_page
    sent = []
    page.on("request", lambda request: sent.append(request.post_data_json) if request.method == "PATCH" else None)
    _settings(page)
    page.get_by_role("button", name="Edit WG700").click()
    dialog = page.get_by_role("dialog", name="Edit WG700")
    product, save = dialog.locator("#ss-item-product"), dialog.get_by_role("button", name="Save changes")
    product.select_option(label="Kawakawa Gin")

    kawakawa, gin = {"source_output_id": str(output_id)}, {"product_mapping_id": str(store.mapping.id)}
    if theirs == "another, and it by the case":
        db.add(
            ProductMapping(
                org_id=store.org_id,
                biz_e_source_output_id=output_id,
                biz_e_product_name="Kawakawa Gin",
                xero_description_pattern="KG case",
                match_type="exact",
                units_per_line=6,
            )
        )
        db.commit()
    picks = {"the same product": [kawakawa], "it, then another": [kawakawa, gin]}.get(theirs, [gin])
    for pick in picks:
        assert store.client.patch(f"/api/crm/invoice-items/{item['id']}", json={"product": pick}).status_code == 200
    dialog.get_by_label("Description").fill("Kawakawa Gin 700ml")
    save.click()
    expect(dialog.get_by_role("alert")).to_contain_text("Nothing was saved.")
    expect(save).to_be_enabled()  # theirs has loaded

    shown = product.evaluate("select => ({ value: select.value, label: select.selectedOptions[0].label })")
    assert shown["label"].startswith("Kawakawa Gin"), shown
    save.click()
    expect(dialog).to_be_hidden()
    (kind, _, shown_id), body = shown["value"].partition(":"), sent[-1]
    if theirs == "the same product":
        assert "product" not in body, "it is saved already"
    else:
        assert body["product"] == {"m": {"product_mapping_id": shown_id}, "o": {"source_output_id": shown_id}}[kind]
    (saved,) = store.client.get("/api/crm/invoice-items").get_json()["items"]
    assert saved["product_name"].startswith("Kawakawa Gin") and saved["description"] == "Kawakawa Gin 700ml"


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


@pytest.mark.parametrize("width", [1440, 1280, 390])
def test_the_approve_question_says_a_product_is_off_and_is_refused_once_it_is_on(sales_page, store, db, width):
    gin = store.mapping.id  # read now: a request detaches the row
    draft = rules._gin_draft(store)
    rules._turn(store, gin, False)
    before = rules._stock(db, store)
    page = sales_page
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(f"{HOST}/crm/invoices")
    page.locator("[data-invoices-list] .iv-item").first.click()
    sheet = page.get_by_role("dialog")
    approve = sheet.get_by_role("button", name="Approve", exact=True)
    approve.click()
    warning = sheet.locator("[data-invoice-off-warning]")
    expect(warning).to_contain_text(f"{rules.PRODUCT} is turned off, so approving takes no stock for it.")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    link = warning.get_by_role("link", name="Open product mappings")
    expect(link).to_have_attribute("href", "/crm/configuration#mappings")

    # Turned on while the question is open: nothing is approved on what it said before.
    rules._turn(store, gin, True)
    sheet.locator("[data-invoice-confirm-button]").click()
    expect(sheet.locator("[data-invoice-error]")).to_contain_text("nothing was approved")
    approve.click()
    expect(sheet.locator("[data-invoice-confirm]")).to_be_visible()
    expect(warning).to_have_count(0)

    # Off again, and approved anyway: the note gives the real reason.
    sheet.get_by_role("button", name="Back", exact=True).click()
    rules._turn(store, gin, False)
    approve.click()
    expect(warning).to_be_visible()
    sheet.locator("[data-invoice-confirm-button]").click()
    expect(sheet.locator("[data-invoice-stock-note]")).to_contain_text(
        f"2 lines took no stock, because {rules.PRODUCT} is turned off; 1 line took no stock"
    )
    assert rules._seen(store, draft["id"])["status"] == "AUTHORISED"
    assert rules._stock(db, store) == before
