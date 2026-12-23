"""A business with no Xero sells, prints, reports, recalls and voids, all in Biz-E, in a browser
(SALES-NX-E2E; spec .agents/specs/sales-without-xero.md AC1-AC5, AC8, AC11, AC13).

One journey through the real pages, from empty Sales settings to a voided sale and a refunded one. Requests go into the
Flask test client, and ``shop`` fails the test if a Xero API client is ever built.
"""

from __future__ import annotations

import re
from decimal import Decimal

import pytest
from playwright.sync_api import expect

from app.core.db.models.lot_hold import LotHold
from app.features.compliant.models.alcohol_product_profile import AlcoholProductProfile
from app.features.crm.models.product_mapping import ProductMapping
from app.features.crm.models.sales_invoice import SalesInvoiceSettings
from app.features.crm.models.sales_invoice_item import SalesInvoiceItem
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice_line_item import XeroInvoiceLineItem
from app.features.crm.sales_calendar import sales_today
from app.features.operational_cases.models.operational_case import OperationalCase
from app.features.operational_cases.models.operational_case_event import OperationalCaseEvent
from app.features.operational_cases.models.operational_case_link import OperationalCaseLink
from app.features.recalls.models import Recall, RecallContact
from tests import test_sales_bize_invoices as invoices
from tests.e2e import test_crm_contact_sync_ui as contact_sync_ui
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_credit_notes import drop_credit_notes
from tests.test_sales_bize_invoices import PRODUCT, _stock

pytestmark = pytest.mark.e2e

db = invoices.db
xero_calls = invoices.xero_calls
sales_page = contact_sync_ui.sales_page
HOST = "https://crm.test"
XERO_WORDS = ("data-xero-sync", "Sync Xero", "Connect Xero and sync", "synced from Xero", "View in Xero")


@pytest.fixture
def shop(db, flask_app, xero_calls):  # noqa: F811
    """A business that has stock (batches of 5 then 20) and nothing set up in Sales yet."""
    from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository

    generator = invoices.shop.__wrapped__(db, flask_app, xero_calls)
    value = next(generator)
    org_id = value.org_id
    output_id = value.mapping.biz_e_source_output_id
    for model in (SalesInvoiceSettings, ProductMapping, XeroContact):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    FeatureSubscriptionRepository(db).grant(org_id, "compliant")
    db.add(
        AlcoholProductProfile(
            org_id=org_id,
            inventory_name=PRODUCT,
            output_id=output_id,
            product_type="spirits",
            pack_volume_ml=Decimal("700"),
            abv_percent=Decimal("44"),
            excise_category="gin",
        )
    )
    db.commit()
    resp = value.client.put(
        "/api/compliant/profile", json={"enabled": True, "settings": {"alcohol_product_types": ["spirits"]}}
    )
    assert resp.status_code == 200, resp.get_json()
    yield value
    drop_credit_notes(db, org_id)
    for model in (
        RecallContact,
        Recall,
        OperationalCaseEvent,
        OperationalCaseLink,
        OperationalCase,
        LotHold,
        XeroInvoiceLineItem,
        SalesInvoiceItem,
        AlcoholProductProfile,
    ):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    db.commit()
    next(generator, None)


@pytest.fixture
def client(shop):
    return shop.client


@pytest.fixture
def page(sales_page):
    errors = []
    sales_page.on("pageerror", lambda error: errors.append(str(error)))
    yield sales_page
    assert errors == []


def _set_up_sales(page):
    page.goto(HOST + "/crm/configuration")
    page.locator(".sales-settings[aria-busy='false']").wait_for()
    details = page.locator("#invoice-details")
    page.locator("#ss-inv-legal").fill("Harbour Street Distilling Limited")
    details.get_by_role("radio", name=re.compile("^Yes")).check()
    page.locator("#ss-inv-gst-number").fill("123-456-789")
    page.locator("#ss-inv-due-days").fill("14")
    details.get_by_role("button", name="Save", exact=True).click()
    expect(details.locator(".ss-saved")).to_be_visible()

    page.locator("[data-ss-add-item]").click()
    page.locator("#ss-item-code").fill("GIN700")
    page.locator("#ss-item-description").fill("Gin 700ml")
    page.locator("#ss-item-price").fill("10")
    option = page.locator("#ss-item-product option", has_text=PRODUCT).first
    page.locator("#ss-item-product").select_option(option.get_attribute("value"))
    page.locator("[data-ss-save-item]").click()
    expect(page.locator("[data-ss-item]")).to_contain_text("GIN700")


def _add_a_customer(page, name):
    page.goto(HOST + "/crm/customers")
    page.locator("[data-new-customer]").first.click()
    page.locator("#new-customer-name").fill(name)
    page.locator("#new-customer-email").fill("orders@example.test")
    page.locator("[data-new-customer-form]").get_by_role("button", name=re.compile("^(Save|Add)")).click()
    page.wait_for_url("**/crm/customers/*")
    expect(page.get_by_role("heading", name=name).first).to_be_visible()


def _tile(page, name):
    page.goto(HOST + "/crm")
    return page.locator(".sales-kpi", has_text=name)


def test_a_business_without_xero_sells_reports_recalls_voids_and_credits(page, shop, db, xero_calls):
    _set_up_sales(page)
    _add_a_customer(page, "Harbour Bar")
    customer_page = page.url

    # Seven bottles, picked from the invoice items, to the customer on whose page we are.
    page.get_by_role("button", name="New invoice").first.click()
    sheet = page.locator("[data-invoice-sheet]")
    sheet.get_by_label("Invoice date").fill(sales_today().isoformat())
    sheet.get_by_label("Item, line 1").select_option(label="GIN700 · Gin 700ml")
    sheet.get_by_label("Quantity, line 1").fill("7")
    page.locator("[data-invoice-save]").click()
    expect(page.locator("[data-invoice-totals]")).to_contain_text("$80.50")
    assert _stock(db, shop) == [5, 20], "a draft takes no stock"
    expect(_tile(page, "This Month")).to_contain_text("$0.00")

    page.goto(customer_page)
    page.get_by_role("tab", name="Invoices").click()
    page.locator(".crm-invoice-header", has_text="Draft").click()
    page.locator("[data-open-bize-invoice]").click()
    sheet.get_by_role("button", name="Approve", exact=True).click()
    page.locator("[data-invoice-confirm-button]").click()
    expect(page.locator("#iv-sheet-title")).to_have_text("Invoice BZ-0001")
    assert _stock(db, shop) == [0, 18], "the oldest batch first, then the next"
    printed = HOST + sheet.get_by_role("link", name="Print").get_attribute("href")

    # The sale is in every report, ex GST.
    expect(_tile(page, "This Month")).to_contain_text("$70.00")
    expect(page.locator(".sales-kpi", has_text="Outstanding")).to_contain_text("$80.50")
    page.goto(HOST + "/crm/analytics")
    top = page.get_by_role("region", name="Top customers", exact=True).locator("tbody tr").first
    expect(top).to_contain_text("Harbour Bar")
    expect(top).to_contain_text("$70")
    page.goto(HOST + "/crm/excise")
    expect(page.locator(".ex-figure", has_text="LAL")).to_contain_text("from 4.9 L sold")

    # The printed invoice, made in Biz-E.
    page.goto(printed)
    for words in ("Tax invoice", "BZ-0001", "Harbour Street Distilling Limited", "123-456-789", "Harbour Bar", "80.50"):
        expect(page.locator("body")).to_contain_text(words)

    # Recalling the second batch finds the customer who has two bottles of it.
    page.goto(HOST + "/core/inventory/view")
    page.get_by_role("button", name=PRODUCT).first.click()
    page.get_by_role("button", name="Recall…").click()
    start = page.locator("[data-rc-start]")
    start.get_by_label("Why").fill("Glass fragments found in one bottle")
    start.get_by_role("button", name="Start recall").click()
    page.wait_for_url("**/core/cases/*")
    contact = page.locator("[data-rc-contact]")
    expect(contact).to_contain_text("Harbour Bar")
    expect(contact).to_contain_text("BZ-0001")

    # None of it needed Xero, and no Sales page mentions a sync.
    for path in ("/crm", customer_page.removeprefix(HOST), "/crm/invoices", "/crm/analytics", "/crm/excise"):
        html = shop.client.get(path).get_data(as_text=True)
        assert [words for words in XERO_WORDS if words in html] == [], path

    # Voiding puts both batches back and takes the sale out of the figures.
    page.goto(HOST + "/crm/invoices")
    page.locator(".iv-item", has_text="BZ-0001").click()
    sheet.get_by_role("button", name="Void", exact=True).click()
    page.locator("[data-invoice-confirm-button]").click()
    expect(page.locator("[data-invoice-status]")).to_have_text("Void")
    assert _stock(db, shop) == [5, 20]
    expect(_tile(page, "This Month")).to_contain_text("$0.00")

    # A second sale is paid, then one bottle comes back: a credit note, and only then the stock.
    page.goto(HOST + "/crm/invoices")
    page.locator("[data-new-invoice]").click()
    page.locator("[data-invoice-customer-search]").fill("Harbour")
    page.locator(".iv-results button").first.click()
    sheet.get_by_label("Invoice date").fill(sales_today().isoformat())
    sheet.get_by_label("Item, line 1").select_option(label="GIN700 · Gin 700ml")
    sheet.get_by_label("Quantity, line 1").fill("2")
    page.locator("[data-invoice-save]").click()
    for action in ("Approve", "Mark as paid"):
        sheet.get_by_role("button", name=action, exact=True).click()
        page.locator("[data-invoice-confirm-button]").click()
        expect(page.locator("[data-invoice-confirm]")).to_have_count(0)
    expect(page.locator("[data-invoice-status]")).to_have_text("Paid")
    expect(page.locator("#iv-sheet-title")).to_have_text("Invoice BZ-0002")
    expect(sheet.get_by_role("button", name="Void", exact=True)).to_be_hidden()

    page.locator("[data-new-credit]").click()
    credit = page.locator("[data-credit-sheet]")
    credit.get_by_label("How many to credit: Gin 700ml").fill("1")
    credit.locator("[data-credit-save]").click()
    credit.get_by_role("button", name="Approve", exact=True).click()
    credit.locator("[data-credit-confirm-button]").click()
    expect(credit.locator("[data-credit-status]")).to_have_text("Approved")
    after_sale = _stock(db, shop)
    assert sum(after_sale) == 23, "a credit note moves no stock"
    credit.get_by_role("link", name="Record what came back").click()
    waiting = page.locator(".sales-returns-pending__item", has_text="CN-0001")
    waiting.get_by_label(re.compile("^How many")).fill("1")
    waiting.locator(".sales-returns-pending__came-back").get_by_role("button").click()
    expect(waiting).to_have_count(0)
    db.expire_all()
    assert sum(_stock(db, shop)) == 24
    expect(_tile(page, "This Month")).to_contain_text("$10.00")
    assert xero_calls == []
