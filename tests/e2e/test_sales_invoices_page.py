"""Making, approving and closing biz-e invoices from the Invoices page, in a browser (SALES-NX-INVOICE-UI).

Same harness as test_crm_contact_sync_ui.py: Playwright routes every request into the Flask test client,
and ``shop`` fails any test in which a Xero API client is built.
"""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from app.features.crm.models.sales_invoice import SalesInvoiceSettings
from app.features.crm.models.xero_contact import XeroContact
from app.features.crm.models.xero_invoice import XeroInvoice
from tests import test_sales_bize_invoices as invoices
from tests.e2e import test_crm_contact_sync_ui as contact_sync_ui
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_invoice_routing import _choose, _connect, _xero_customer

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
    sheet = page.locator("[data-invoice-sheet]")  # a customer's page also holds the Xero form
    sheet.get_by_label(f"Description, line {line}").fill(description)
    sheet.get_by_label(f"Quantity, line {line}").fill(str(quantity))
    sheet.get_by_label(f"Unit price, line {line}").fill(str(price))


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
    # Xero doesn't know this customer: they are asked about here, before anything is typed.
    page.get_by_role("radio", name=re.compile("^Xero")).check()
    page.get_by_role("dialog").get_by_role("button", name="Continue").click()
    link = page.get_by_role("dialog", name="Find Corner Store in Xero")
    expect(link).to_be_visible()
    assert db.query(XeroInvoice).filter(XeroInvoice.org_id == shop.org_id).count() == 0
    page.keyboard.press("Escape")
    expect(link).to_be_hidden()
    page.get_by_role("radio", name=re.compile("^biz-e")).check()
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


def _the_xero_form_has(page, *, description, quantity, price, gst):
    form = page.locator(".cd-invoice-sheet")  # not the biz-e sheet, which has the same title and is closing
    expect(form).to_be_visible()
    expect(form.get_by_label("Quantity, line 1")).to_have_value(quantity)
    expect(form.get_by_label("Unit price, line 1")).to_have_value(price)
    line = page.evaluate("() => Alpine.$data(document.querySelector('.customer-page')).invoiceForm.line_items[0]")
    assert (line["description"], line["tax_type"]) == (description, gst)


@pytest.mark.parametrize("start", ["invoices", "customer"])
def test_lines_typed_for_biz_e_go_along_when_the_invoice_is_switched_to_xero(page, shop, db, start):
    _connect(db, shop)
    assert _choose(shop, "ask").status_code == 200
    known = _xero_customer(db, shop)
    if start == "invoices":
        page.goto(PAGE)
        page.locator("[data-new-invoice]").click()
        page.locator("[data-invoice-customer-search]").fill("Xero Store")
        page.locator(".iv-results button").first.click()
    else:
        page.goto(f"https://crm.test/crm/customers/{known.id}")
        page.get_by_role("button", name="New invoice").first.click()
    page.get_by_role("radio", name=re.compile("^biz-e")).check()
    _write(page, description="Barrel share", quantity=3, price="42.5")
    page.get_by_role("radio", name=re.compile("^Xero")).check()
    page.get_by_role("dialog").get_by_role("button", name="Continue").click()
    page.wait_for_url(f"**/crm/customers/{known.id}")
    _the_xero_form_has(page, description="Barrel share", quantity="3", price="42.5", gst="OUTPUT2")


def test_a_customers_page_opened_before_xero_was_connected_says_so_and_carries_on(page, shop, db):
    known = _xero_customer(db, shop)
    page.goto(f"https://crm.test/crm/customers/{known.id}")
    page.get_by_role("button", name="New invoice").first.click()
    _write(page, description="Barrel share", quantity=3, price="42.5")
    _connect(db, shop)
    page.locator("[data-invoice-save]").click()  # refused: invoices go to Xero now
    expect(page.locator("[data-invoice-stale]")).to_contain_text("What you typed comes with you")
    expect(page.locator("[data-invoice-save]")).to_be_hidden()
    page.locator("[data-invoice-reload]").click()
    _the_xero_form_has(page, description="Barrel share", quantity="3", price="42.5", gst="OUTPUT2")
    assert db.query(XeroInvoice).filter(XeroInvoice.org_id == shop.org_id).count() == 0


def test_an_invoices_page_opened_before_xero_was_connected_offers_a_reload(page, shop, db):
    page.goto(PAGE)
    expect(page.locator("[data-new-invoice]")).to_be_visible()
    _connect(db, shop)
    page.locator("[data-new-invoice]").click()
    expect(page.locator("[data-invoice-stale]")).to_contain_text("Reload it to choose")
    page.locator("[data-invoice-reload]").click()
    expect(page.locator("[data-invoice-destination-prompt]")).to_be_visible()


def test_the_keyboard_goes_into_the_sheet_and_escape_closes_it(page, shop):
    page.goto(PAGE)
    page.locator("[data-new-invoice]").click()
    expect(page.get_by_role("dialog")).to_be_focused()
    expect(page.locator("[data-invoice-customer-search]")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.get_by_role("dialog")).to_be_hidden()
    expect(page.locator("[data-new-invoice]")).to_be_focused()


def test_an_edit_made_elsewhere_is_shown_before_the_invoice_is_approved(page, shop):
    """Two people: the draft is open on one screen while it changes on another, before and after the question."""
    draft = invoices._draft(shop, lines=[invoices._line(shop, quantity=1)])
    url = f"/api/crm/invoices/{draft['id']}"
    page.goto(PAGE)
    _row(page, "Corner Store").click()
    sheet = page.locator("[data-invoice-sheet]")
    approve = sheet.get_by_role("button", name="Approve", exact=True)
    expect(page.locator("[data-invoice-totals]")).to_contain_text("$11.50")

    assert shop.client.patch(url, json={"line_items": [invoices._line(shop, quantity=3)]}).status_code == 200
    approve.click()
    expect(sheet).to_contain_text("This invoice changed since you opened it")
    expect(page.locator("[data-invoice-totals]")).to_contain_text("$34.50")

    approve.click()
    expect(sheet).to_contain_text("It becomes BZ-0001 for $34.50")
    assert shop.client.patch(url, json={"line_items": [invoices._line(shop, quantity=2)]}).status_code == 200
    page.locator("[data-invoice-confirm-button]").click()
    expect(sheet).to_contain_text("changed while you were looking at it")
    approve.click()
    expect(sheet).to_contain_text("It becomes BZ-0001 for $23.00")
    page.locator("[data-invoice-confirm-button]").click()
    expect(page.locator("#iv-sheet-title")).to_have_text("Invoice BZ-0001")


@pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])
def test_an_edit_from_an_old_page_keeps_what_somebody_else_saved(page, shop, size):
    """The draft is being edited on one screen while its lines, then its reference, change on another."""
    page.set_viewport_size({"width": size[0], "height": size[1]})
    draft = invoices._draft(shop, lines=[invoices._line(shop, quantity=1)])
    url = f"/api/crm/invoices/{draft['id']}"
    page.goto(PAGE)
    _row(page, "Corner Store").click()
    page.locator("[data-invoice-sheet]").get_by_role("button", name="Edit", exact=True).click()
    reference = page.get_by_label("Reference")
    save, said = page.locator("[data-invoice-save]"), page.locator("[data-invoice-error]")

    theirs = invoices._line(shop, quantity=3, id=draft["line_items"][0]["id"])  # as the page edits a line
    assert shop.client.patch(url, json={"line_items": [theirs]}).status_code == 200
    reference.fill("PO 7")
    save.click()
    expect(said).to_contain_text("Someone changed the lines while you had it open. Nothing was saved.")
    expect(page.get_by_label("Quantity, line 1")).to_have_value(re.compile(r"^3(\.0+)?$"))
    expect(reference).to_have_value("PO 7")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    save.click()
    expect(page.locator("[data-invoice-notice]")).to_have_text("Changes saved.")
    saved = shop.client.get(url).get_json()["invoice"]
    assert (saved["reference"], saved["total"]) == ("PO 7", 34.5)


@pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])
def test_the_total_saved_is_the_one_on_screen_after_gst_registration_changed(page, shop, db, size):
    """The draft was saved with GST. Registration is switched off while it is being edited."""
    page.set_viewport_size({"width": size[0], "height": size[1]})
    draft = invoices._draft(shop, lines=[invoices._line(shop, quantity=1)])
    page.goto(PAGE)
    _row(page, "Corner Store").click()
    page.locator("[data-invoice-sheet]").get_by_role("button", name="Edit", exact=True).click()
    page.get_by_label("Reference").fill("PO 7")
    settings = db.query(SalesInvoiceSettings).filter_by(org_id=shop.org_id).one()
    settings.gst_registered, settings.gst_number = False, None
    db.commit()
    save, said = page.locator("[data-invoice-save]"), page.locator("[data-invoice-error]")
    save.click()
    expect(said).to_contain_text("You are no longer GST registered, so this invoice comes to $10.00.")
    expect(page.get_by_label("Reference")).to_have_value("PO 7")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    save.click()
    expect(page.locator("[data-invoice-notice]")).to_have_text("Changes saved.")
    saved = shop.client.get(f"/api/crm/invoices/{draft['id']}").get_json()["invoice"]
    assert (saved["reference"], saved["total"]) == ("PO 7", 10)
