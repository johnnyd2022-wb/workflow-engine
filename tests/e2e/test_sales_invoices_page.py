"""Making, approving and closing Biz-E invoices from the Invoices page, in a browser (SALES-NX-INVOICE-UI).

Same harness as test_crm_contact_sync_ui.py: Playwright routes every request into the Flask test client,
and ``shop`` fails any test in which a Xero API client is built.
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice import XeroInvoice
from tests import test_sales_bize_invoices as invoices
from tests.e2e import test_crm_contact_sync_ui as contact_sync_ui
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_invoice_routing import _connect

pytestmark = pytest.mark.e2e

db = invoices.db
shop = invoices.shop
xero_calls = invoices.xero_calls
sales_page = contact_sync_ui.sales_page
PAGE = "https://crm.test/crm/invoices"


@pytest.fixture
def client(shop):
    return shop.client


@pytest.fixture
def page(sales_page):
    errors = []
    sales_page.on("pageerror", lambda error: errors.append(str(error)))
    yield sales_page
    assert errors == []


def _write(page, *, description, quantity, price, line=1):
    page.get_by_label(f"Description, line {line}").fill(description)
    page.get_by_label(f"Quantity, line {line}").fill(str(quantity))
    page.get_by_label(f"Unit price, line {line}").fill(str(price))


def _row(page, text):
    return page.locator("[data-invoices-list] .iv-item", has_text=text)


@pytest.mark.parametrize("width", [1440, 390])
def test_an_invoice_from_first_customer_to_paid(page, shop, db, width):
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(PAGE)
    expect(page.get_by_role("heading", name="No invoices yet")).to_be_visible()
    page.locator("[data-new-invoice]").click()
    sheet = page.get_by_role("dialog")

    # A customer who isn't there yet is added without leaving the invoice.
    page.locator("[data-invoice-customer-search]").fill("Harbour Bar")
    sheet.get_by_role("button", name=re.compile("Add “Harbour Bar”")).click()
    expect(sheet.get_by_label("Name", exact=True)).to_be_focused()
    sheet.get_by_role("button", name="Save customer").click()
    expect(sheet.locator(".iv-chosen")).to_contain_text("Harbour Bar")

    _write(page, description="Distillery tour", quantity=3, price="35")
    sheet.get_by_role("button", name="+ Add a line").click()
    page.locator("[data-invoice-save]").click()  # the untouched second line is left out
    expect(page.locator("[data-invoice-notice]")).to_have_text("Draft saved.")
    expect(page.locator("[data-invoice-totals]")).to_contain_text("$120.75")

    sheet.get_by_role("button", name="Approve", exact=True).click()
    page.locator("[data-invoice-confirm-button]").click()
    expect(page.locator("[data-invoice-status]")).to_have_text("Awaiting payment")
    expect(page.locator("#iv-sheet-title")).to_have_text("Invoice BZ-0001")

    sheet.get_by_role("button", name="Mark as paid").click()
    page.locator("[data-invoice-confirm-button]").click()
    expect(page.locator("[data-invoice-status]")).to_have_text("Paid")
    for gone in ("Edit", "Void", "Mark as paid"):
        expect(sheet.get_by_role("button", name=gone, exact=True)).to_be_hidden()
    sheet.get_by_role("button", name="Close invoice").click()
    expect(_row(page, "Harbour Bar")).to_contain_text("Paid")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    saved = db.query(XeroInvoice).filter(XeroInvoice.org_id == shop.org_id).one()
    assert (saved.source, saved.status, str(saved.total)) == ("bize", "PAID", "120.7500")
    assert db.query(XeroContact).filter_by(org_id=shop.org_id, name="Harbour Bar").count() == 1


def test_a_line_with_nothing_on_it_is_refused_then_an_edit_and_a_void(page, shop):
    page.goto(PAGE)
    page.locator("[data-new-invoice]").click()
    page.locator("[data-invoice-customer-search]").fill("Corner")
    page.locator(".iv-results button").first.click()
    _write(page, description="", quantity=1, price="20")
    page.locator("[data-invoice-save]").click()
    expect(page.locator("[data-invoice-error]")).to_have_text("Line 1 needs a description.")
    expect(page.get_by_label("Description, line 1")).to_be_focused()
    page.get_by_label("Description, line 1").fill("Tasting")
    page.locator("[data-invoice-save]").click()

    sheet = page.get_by_role("dialog")
    sheet.get_by_role("button", name="Edit", exact=True).click()
    page.get_by_label("Quantity, line 1").fill("2")
    page.locator("[data-invoice-save]").click()
    expect(page.locator("[data-invoice-notice]")).to_have_text("Changes saved.")
    expect(page.locator("[data-invoice-totals]")).to_contain_text("$46.00")

    sheet.get_by_role("button", name="Approve", exact=True).click()
    page.locator("[data-invoice-confirm-button]").click()
    sheet.get_by_role("button", name="Void", exact=True).click()
    page.locator("[data-invoice-confirm-button]").click()
    expect(page.locator("[data-invoice-status]")).to_have_text("Void")
    sheet.get_by_role("button", name="Close invoice").click()
    page.get_by_label("Status").select_option("void")
    expect(_row(page, "BZ-0001")).to_be_visible()
    page.get_by_label("Status").select_option("draft")
    expect(page.get_by_role("heading", name="No invoices match")).to_be_visible()


def test_asked_each_time_nothing_is_saved_until_somebody_chooses(page, shop, db):
    _connect(db, shop)
    page.goto(PAGE)
    page.locator("[data-invoice-destination-prompt]").get_by_role("button", name="Ask each time").click()
    expect(page.locator("[data-invoice-destination-prompt]")).to_be_hidden()
    page.reload()
    expect(page.locator("[data-new-invoice]")).to_be_visible()
    expect(page.locator("[data-invoice-destination-prompt]")).to_be_hidden()

    page.locator("[data-new-invoice]").click()
    page.locator("[data-invoice-customer-search]").fill("Corner")
    page.locator(".iv-results button").first.click()
    expect(page.locator("[data-invoice-save]")).to_be_disabled()
    # Xero doesn't know this customer: said here, before anything is typed.
    page.get_by_role("radio", name=re.compile("^Xero")).check()
    page.get_by_role("dialog").get_by_role("button", name="Continue").click()
    expect(page.get_by_role("dialog")).to_contain_text("only in Biz-E")
    page.get_by_role("radio", name=re.compile("^Biz-E")).check()
    _write(page, description="Tasting", quantity=1, price="20")
    page.locator("[data-invoice-save]").click()
    expect(page.locator("[data-invoice-notice]")).to_have_text("Draft saved.")
    assert db.query(XeroInvoice).filter(XeroInvoice.org_id == shop.org_id).one().source == "bize"


def test_a_customers_page_opens_the_same_sheet_for_them(page, shop):
    page.goto(f"https://crm.test/crm/customers/{shop.contact.id}")
    page.get_by_role("button", name="New invoice").first.click()
    sheet = page.locator("[data-invoice-sheet]")
    expect(sheet.locator(".iv-chosen")).to_contain_text("Corner Store")
    _write(page, description="Tasting", quantity=1, price="20")
    page.locator("[data-invoice-save]").click()
    expect(page.locator("[data-invoice-notice]")).to_have_text("Draft saved.")
