"""Who paid for stock, on every Add Inventory screen, in a real browser (wb LIVE-COGS-PAIDBY)."""

from __future__ import annotations

from uuid import UUID

import pytest
from playwright.sync_api import expect

from app.core.db.models.user import UserRole
from tests.e2e.conftest import login_through_ui
from tests.e2e.test_boosted_navigation import _boost
from tests.e2e.test_costing_purchases_browser import _allocations, _org_with_purchases

pytestmark = pytest.mark.e2e

PHONE = {"width": 390, "height": 844}


@pytest.fixture
def org_id(fresh_user, page, app_url, db):
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository

    user = fresh_user(UserRole.ADMIN)
    FeatureSubscriptionRepository(db).grant(UUID(user["org_id"]), "costing")
    db.commit()
    login_through_ui(page, user["email"], user["password"])
    page.set_viewport_size(PHONE)
    return UUID(user["org_id"])


def _stock(page, app_url):
    """Each lot's name -> its cost answer, as the lot panel reads it."""
    items = page.request.get(app_url + "/api/core/inventory").json()["inventory_items"]
    return {i["name"]: page.request.get(f"{app_url}/api/core/costing/lots/{i['id']}/cost").json() for i in items}


def _payer(cost):
    return [r["choice"] and r["choice"]["name"] for r in cost["paid_for"]]


def _fits(page):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), "the page scrolls sideways"


def test_adding_by_hand_with_no_xero_keeps_who_paid(org_id, page, app_url):
    page.goto(app_url + "/core/inventory/add/manual")
    payer = page.get_by_label("Paid for by")
    expect(payer).to_have_value("")
    expect(page.get_by_label("Xero purchase")).to_have_count(0)  # nothing waiting: not asked
    _fits(page)
    page.fill("#add-inventory-name", "Kawakawa leaf")
    page.fill("#add-inventory-quantity", "5")
    page.fill("#cost-total-paid", "50")
    payer.select_option(label="Owner personally")
    page.click("#add-inv-manual-submit-btn")
    page.wait_for_url("**/core")
    cost = _stock(page, app_url)["Kawakawa leaf"]
    assert (_payer(cost), float(cost["unit_cost"])) == (["Owner personally"], 10)


def test_linking_the_purchase_fills_the_total_and_costs_it_once(org_id, page, app_url, db):
    (line_id,) = _org_with_purchases(db, org_id, ["40"])
    page.goto(app_url + "/core/inventory/add/manual")
    purchase = page.get_by_label("Xero purchase")
    purchase.select_option(value=str(line_id))
    total = page.locator("#cost-total-paid")
    expect(total).to_have_value("40")
    expect(page.locator("#cost-paid-for-purchase-hint")).to_contain_text("counts once")
    purchase.select_option(value="")
    expect(total).to_have_value("")
    purchase.select_option(value=str(line_id))
    page.fill("#add-inventory-name", "Juniper berries")
    page.fill("#add-inventory-quantity", "4")
    page.click("#add-inv-manual-submit-btn")
    page.wait_for_url("**/core")
    cost = _stock(page, app_url)["Juniper berries"]
    assert (cost["source"], float(cost["unit_cost"])) == ("purchase", 10)
    assert [a.amount for a in _allocations(db, line_id)] == [40]


def test_a_purchase_that_cant_pay_says_so_after_the_stock_is_added(org_id, page, app_url, db):
    (line_id,) = _org_with_purchases(db, org_id, ["40"])
    page.goto(app_url + "/core/inventory/add/manual")
    page.get_by_label("Xero purchase").select_option(value=str(line_id))
    page.fill("#cost-total-paid", "60")
    expect(page.locator("#cost-paid-for-purchase-hint")).to_contain_text("Only $40.00 is left")
    page.fill("#add-inventory-name", "Juniper berries")
    page.fill("#add-inventory-quantity", "4")
    page.click("#add-inv-manual-submit-btn")
    sheet = page.get_by_role("dialog", name="Your stock was added")
    expect(sheet).to_contain_text("That purchase has only $40.00 left on it")
    # Polled, because the sheet slides up from the bottom and rests against it.
    page.wait_for_function(
        "() => Math.abs(document.querySelector('dialog[open]').getBoundingClientRect().bottom - innerHeight) <= 1"
    )
    sheet.get_by_role("button", name="Continue").click()
    page.wait_for_url("**/core")
    assert float(_stock(page, app_url)["Juniper berries"]["unit_cost"]) == 15
    assert _allocations(db, line_id) == []


def test_scanning_and_a_file_ask_who_paid_too(org_id, page, app_url):
    page.goto(app_url + "/core/inventory/add/barcode")
    page.fill("#barcode-manual-input", "9400000000017")
    page.click("#barcode-continue-btn")
    page.locator("#barcode-add-inventory-form").wait_for()
    page.fill("#barcode-inv-name", "Scanned gin")
    page.fill("#barcode-inv-quantity", "2")
    page.get_by_label("Paid for by").select_option(label="Credit card")
    _fits(page)
    page.get_by_role("button", name="Add Inventory Item").click()
    page.wait_for_url("**/core")

    page.goto(app_url + "/core/inventory/add/csv")
    page.get_by_label("Paid for by").select_option(label="Owner personally")
    _fits(page)
    text = b"Item Name,Quantity,Unit\nOrris root,2,kg\n"
    page.locator("#csv-file-input").set_input_files({"name": "a.csv", "mimeType": "text/csv", "buffer": text})
    page.click("#csv-review-accept")
    page.wait_for_url("**/core")
    stock = _stock(page, app_url)
    assert (_payer(stock["Scanned gin"]), _payer(stock["Orris root"])) == (["Credit card"], ["Owner personally"])


def test_the_list_is_changed_on_costs_and_old_stock_reads_the_new_name(org_id, page, app_url):
    page.goto(app_url + "/core/inventory/add/manual")
    page.get_by_label("Paid for by").select_option(label="Credit card")
    page.fill("#add-inventory-name", "Kawakawa leaf")
    page.fill("#add-inventory-quantity", "5")
    page.click("#add-inv-manual-submit-btn")
    page.wait_for_url("**/core")

    page.goto(app_url + "/core/costing/costs#paid-for")
    page.locator("[data-costs-root][aria-busy='false']").wait_for()
    section = page.locator("#paid-for")
    expect(section.get_by_role("heading", name="Who pays for stock")).to_be_in_viewport()
    section.get_by_role("button", name="Rename Credit card").click()
    sheet = page.get_by_role("dialog", name="Rename Credit card")
    sheet.get_by_label("Name").fill("owner PERSONALLY")
    sheet.get_by_role("button", name="Save").click()
    expect(sheet.get_by_role("alert")).to_contain_text("already on the list")
    sheet.get_by_label("Name").fill("ANZ Visa")
    sheet.get_by_role("button", name="Save").click()
    section.get_by_role("button", name="Stop using ANZ Visa").click()
    expect(section).to_contain_text("ANZ Visa (not in use)")
    section.get_by_role("button", name="Add a choice").click()
    sheet = page.get_by_role("dialog", name="Add a choice")
    sheet.get_by_label("Name").fill("Sam’s card")
    sheet.get_by_role("button", name="Save").click()
    expect(section).to_contain_text("Sam’s card")
    _fits(page)

    page.goto(app_url + "/core/inventory/add/manual")
    expect(page.get_by_label("Paid for by").locator("option")).to_have_text(
        ["Not recorded", "Business account", "Owner personally", "Sam’s card"], use_inner_text=False
    )

    (item,) = page.request.get(app_url + "/api/core/inventory").json()["inventory_items"]
    page.goto(f"{app_url}/core/inventory/view?item={item['id']}")
    payers = page.locator(".cost-payers")
    expect(payers).to_contain_text("ANZ Visa")
    payers.get_by_role("button", name="Change who paid").click()
    payers.get_by_label("Who paid").select_option(label="Sam’s card")
    expect(payers.locator(".cost-payers__name")).to_have_text("Sam’s card")
    assert _payer(_stock(page, app_url)["Kawakawa leaf"]) == ["Sam’s card"]


def _upload(page, name):
    page.set_input_files(
        "#csv-file-input",
        {"name": "stock.csv", "mimeType": "text/csv", "buffer": f"Item Name,Quantity,Unit\n{name},5,kg\n".encode()},
    )
    page.locator("#csv-review-accept").click()


def test_a_second_in_page_visit_to_the_csv_page_asks_who_paid_again(org_id, page, app_url):
    """The page kept its first visit's field on window, so a second visit in the same tab showed no
    "Paid for by" and quietly recorded the first visit's answer (wb E2E-BOOSTED-CSV-UPLOAD-RED)."""
    page.goto(app_url + "/core/inventory/add/csv")
    page.get_by_label("Paid for by").select_option(label="Owner personally")
    _boost(page, "/core/settings")
    expect(page.get_by_label("Paid for by")).to_have_count(0)
    _boost(page, "/core/inventory/add/csv")

    expect(page.get_by_label("Paid for by")).to_have_count(1)
    expect(page.get_by_label("Paid for by")).to_have_value("")
    _upload(page, "Bay leaf")
    page.wait_for_url("**/core")
    assert _payer(_stock(page, app_url)["Bay leaf"]) == [None]


def test_a_save_left_unfinished_does_not_answer_for_the_next_visits_file(org_id, page, app_url):
    page.goto(app_url + "/core/inventory/add/csv")
    first_answer_lost = []

    def lose_the_first_answer(route):
        if first_answer_lost:
            return route.continue_()
        first_answer_lost.append(route.fetch().status)
        return route.abort()

    page.route("**/api/core/inventory/csv-commit", lose_the_first_answer)
    _upload(page, "Bay leaf")
    expect(page.get_by_role("button", name="Try again")).to_be_visible()
    _boost(page, "/core/settings")
    _boost(page, "/core/inventory/add/csv")
    _upload(page, "Star anise")
    page.wait_for_url("**/core")
    assert first_answer_lost == [200]
    assert set(_stock(page, app_url)) == {"Bay leaf", "Star anise"}
