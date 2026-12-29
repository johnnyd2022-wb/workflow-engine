"""Writing, approving and voiding a credit note from a biz-e invoice, in a browser (SALES-NX-CREDIT-UI).

Same harness as test_sales_invoices_page.py: every request goes into the Flask test client, and ``shop``
fails any test in which a Xero API client is built.
"""

from __future__ import annotations

import os
import re

import pytest
from playwright.sync_api import expect

from tests import test_sales_bize_credit_notes as credits
from tests.e2e import test_crm_contact_sync_ui as contact_sync_ui
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_credit_notes import _approve, _credit, _credit_line, _invoice, _sold
from tests.test_sales_bize_credit_notes_integrity import _set_gst
from tests.test_sales_bize_invoices import _stock

pytestmark = pytest.mark.e2e

db = credits.db
shop = credits.shop
xero_calls = credits.xero_calls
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


def _open(page, number="BZ-0001"):
    page.goto(PAGE)
    page.locator("[data-invoices-list] .iv-item", has_text=number).click()
    expect(page.locator("#iv-sheet-title")).to_have_text(f"Invoice {number}")
    return page.locator("[data-credit-sheet]")


def _pay(shop, invoice):
    resp = shop.client.post(f"/api/crm/invoices/{invoice['id']}/mark-paid", json={"confirm": True})
    assert resp.status_code == 200, resp.get_json()


@pytest.mark.parametrize("width", [1440, 390])
def test_part_of_an_invoice_is_credited_and_the_stock_question_follows(page, shop, db, width):
    page.set_viewport_size({"width": width, "height": 844})
    invoice = _sold(shop, quantity=3)  # $30 + GST
    stock = _stock(db, shop)
    sheet = _open(page)
    page.locator("[data-new-credit]").click()
    expect(sheet.get_by_role("dialog")).to_be_focused()
    expect(sheet).to_contain_text("$34.50 can be credited")

    # Nothing chosen, then more than was sold: refused here, with the cursor on the field.
    sheet.locator("[data-credit-save]").click()
    expect(sheet.locator("[data-credit-error]")).to_have_text("Enter how many to credit, or add an amount.")
    quantity = sheet.get_by_label("How many to credit")
    quantity.fill("4")
    sheet.locator("[data-credit-save]").click()
    expect(sheet.locator("[data-credit-error]")).to_contain_text("only 3 can be credited")
    expect(quantity).to_be_focused()
    quantity.fill("1")
    expect(sheet.locator("[data-credit-totals]")).to_contain_text("$11.50")
    sheet.locator("[data-credit-save]").click()
    expect(sheet.locator("[data-credit-notice]")).to_contain_text("doesn’t count until it is approved")
    assert _invoice(shop, invoice)["amount_due"] == 34.5

    sheet.get_by_role("button", name="Approve", exact=True).click()
    expect(sheet.locator("[data-credit-confirm-text]")).to_contain_text(
        "It credits $11.50. $23.00 will be left to pay on BZ-0001. No stock moves"
    )
    sheet.locator("[data-credit-confirm-button]").click()
    expect(page.locator("#iv-credit-title")).to_have_text("Credit note CN-0001")
    expect(sheet.locator("[data-credit-status]")).to_have_text("Approved")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert _stock(db, shop) == stock

    # Closing it leaves the invoice open behind, with the credit listed and less to pay.
    page.keyboard.press("Escape")
    expect(sheet.get_by_role("dialog")).to_be_hidden()
    behind = page.locator("[data-invoice-sheet]")
    expect(behind.locator("[data-invoice-credits]")).to_contain_text("CN-0001")
    expect(behind.locator(".iv-facts")).to_contain_text("$23.00")
    behind.get_by_role("button", name=re.compile("CN-0001")).click()
    sheet.get_by_role("link", name="Record what came back").click()
    expect(page.get_by_role("heading", name="Did stock come back?")).to_be_in_viewport()
    expect(page.locator(".sales-returns-pending__item")).to_contain_text("CN-0001")


def test_a_draft_is_edited_and_deleted_and_an_approved_one_voided(page, shop):
    invoice = _sold(shop, quantity=3)
    sheet = _open(page)
    page.locator("[data-new-credit]").click()
    sheet.get_by_role("button", name="+ Add another amount").click()
    expect(sheet.locator('[data-field="desc"]').last).to_be_focused()  # or it takes the cursor from the next field
    sheet.get_by_label("What amount 1 is for").fill("Wrong price")
    sheet.get_by_label("Amount 1", exact=True).fill("5")
    sheet.locator("[data-credit-save]").click()
    sheet.get_by_role("button", name="Edit", exact=True).click()
    expect(sheet.get_by_label("What amount 1 is for")).to_have_value("Wrong price")
    sheet.get_by_label("Amount 1", exact=True).fill("6")
    sheet.locator("[data-credit-save]").click()
    expect(sheet.locator("[data-credit-totals]")).to_contain_text("$6.90")

    sheet.get_by_role("button", name="Approve", exact=True).click()
    sheet.locator("[data-credit-confirm-button]").click()
    expect(sheet.locator("[data-credit-notice]")).to_have_text(
        "Approved as CN-0001. Print or download it to send to your customer."
    )
    expect(sheet.locator("[data-credit-stock]")).to_be_hidden()  # an amount never asks about stock
    sheet.get_by_role("button", name="Void", exact=True).click()
    sheet.locator("[data-credit-confirm-button]").click()
    expect(sheet.locator("[data-credit-status]")).to_have_text("Void")
    assert _invoice(shop, invoice)["amount_due"] == 34.5
    sheet.get_by_role("button", name="Done").click()

    page.locator("[data-new-credit]").click()
    sheet.get_by_role("button", name="Credit everything").click()
    sheet.locator("[data-credit-save]").click()
    sheet.get_by_role("button", name="Delete draft").click()
    sheet.locator("[data-credit-confirm-button]").click()
    expect(sheet.get_by_role("dialog")).to_be_hidden()
    expect(page.locator("[data-invoice-credits] li")).to_have_count(1)


@pytest.mark.parametrize(("issued", "now", "amount"), [(True, False, 11.5), (False, True, 10.0)])
def test_the_amount_shown_is_the_amount_credited_when_gst_registration_changed_since(
    page, shop, db, issued, now, amount
):
    """A credit follows the registration its invoice was issued under, on screen as on the server."""
    _set_gst(db, shop, issued)
    invoice = _sold(shop, quantity=3)
    _set_gst(db, shop, now)
    owed = _invoice(shop, invoice)["amount_due"]
    sheet = _open(page)
    page.locator("[data-new-credit]").click()
    sheet.get_by_role("button", name="+ Add another amount").click()  # an added amount has GST unless told not to
    expect(sheet.locator('[data-field="desc"]').last).to_be_focused()  # or it takes the cursor from the next field
    sheet.get_by_label("What amount 1 is for").fill("Wrong price")
    sheet.get_by_label("Amount 1", exact=True).fill("10")
    expect(sheet.locator("[data-credit-totals] .iv-totals__grand")).to_contain_text(f"${amount:.2f}")
    sheet.locator("[data-credit-save]").click()
    sheet.get_by_role("button", name="Approve", exact=True).click()
    expect(sheet.locator("[data-credit-confirm-text]")).to_contain_text(
        f"It credits ${amount:.2f}. ${owed - amount:.2f} will be left to pay"
    )
    sheet.locator("[data-credit-confirm-button]").click()
    expect(sheet.locator("[data-credit-notice]")).to_contain_text("Approved as CN-0001.")
    (note,) = shop.client.get(f"/api/crm/invoices/{invoice['id']}/credit-notes").get_json()["credit_notes"]
    assert note["total"] == amount
    assert _invoice(shop, invoice)["amount_due"] == owed - amount


def test_a_paid_invoice_is_credited_as_a_refund_that_cannot_be_voided(page, shop):
    invoice = _sold(shop, quantity=3)
    _approve(shop, _credit(shop, invoice, [_credit_line(shop, quantity=1)]))
    _pay(shop, invoice)
    page.goto(f"https://crm.test/crm/customers/{shop.contact.id}")  # the customer's page has it too
    page.get_by_role("tab", name="Invoices").click()
    page.locator(".crm-invoice-header", has_text="BZ-0001").first.click()
    page.locator("[data-open-bize-invoice]").first.click()
    page.locator("[data-new-credit]").click()
    sheet = page.locator("[data-credit-sheet]")
    expect(sheet).to_contain_text("2 left to credit")
    sheet.get_by_role("button", name="Credit everything").click()
    sheet.locator("[data-credit-save]").click()
    sheet.get_by_role("button", name="Approve", exact=True).click()
    expect(sheet.locator("[data-credit-confirm-text]")).to_contain_text("already paid, so pay the refund")
    sheet.locator("[data-credit-confirm-button]").click()
    expect(sheet.locator("[data-credit-notice]")).to_have_text(
        "Approved as CN-0002. Print or download it to send to your customer."
    )
    expect(sheet.get_by_role("button", name="Void", exact=True)).to_be_hidden()


def test_a_change_made_elsewhere_is_shown_before_anything_is_approved(page, shop):
    """Two people: the sheet is open on one screen while the draft, then the invoice, change on another."""
    invoice = _sold(shop, quantity=3)
    draft = _credit(shop, invoice, [_credit_line(shop, quantity=1)])
    sheet = _open(page)
    page.locator("[data-invoice-credits]").get_by_role("button", name=re.compile("Draft credit note")).click()
    approve = sheet.get_by_role("button", name="Approve", exact=True)
    expect(sheet.locator("[data-credit-totals]")).to_contain_text("$11.50")

    three = {"line_items": [_credit_line(shop, quantity=3)]}
    assert shop.client.patch(f"/api/crm/credit-notes/{draft['id']}", json=three).status_code == 200
    approve.click()
    expect(sheet.locator("[data-credit-error]")).to_contain_text("changed since you opened it")
    expect(sheet.locator("[data-credit-totals]")).to_contain_text("$34.50")

    # Paid while the question is on screen: the server refuses it, and the next question says so.
    approve.click()
    expect(sheet.locator("[data-credit-confirm-text]")).to_contain_text("It credits $34.50. $0.00 will be left to pay")
    _pay(shop, invoice)
    sheet.locator("[data-credit-confirm-button]").click()
    expect(sheet.locator("[data-credit-error]")).to_contain_text("changed while you were looking at it")
    approve.click()
    expect(sheet.locator("[data-credit-confirm-text]")).to_contain_text("already paid, so pay the refund")
    sheet.locator("[data-credit-confirm-button]").click()
    expect(sheet.locator("[data-credit-notice]")).to_have_text(
        "Approved as CN-0001. Print or download it to send to your customer."
    )
    expect(sheet.get_by_role("button", name="Void", exact=True)).to_be_hidden()


def test_an_approved_credit_note_is_printed_and_downloaded_from_its_sheet(page, shop):
    invoice = _sold(shop, quantity=3)
    note = _approve(shop, _credit(shop, invoice, [_credit_line(shop, quantity=1)]))
    sheet = _open(page)
    page.locator("[data-invoice-credits]").get_by_role("button", name=re.compile("CN-0001")).click()
    expect(sheet.locator("[data-credit-print]")).to_have_attribute("href", f"/crm/credit-notes/{note['id']}/print")
    with page.expect_download() as download:
        sheet.locator("[data-credit-download]").click()
    assert download.value.suggested_filename == "CN-0001.pdf"
    page.goto(f"https://crm.test/crm/credit-notes/{note['id']}/print")
    expect(page.get_by_role("heading", name="Credit note", exact=True)).to_be_visible()
    expect(page.locator(".ip-facts")).to_contain_text("BZ-0001")


@pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])
def test_an_edit_from_an_old_page_keeps_what_somebody_else_saved(page, shop, size):
    """The draft is being edited on one screen while its lines change on another, twice."""
    page.set_viewport_size({"width": size[0], "height": size[1]})
    invoice = _sold(shop, quantity=3)
    draft = _credit(shop, invoice, [_credit_line(shop, quantity=1)])
    url = f"/api/crm/credit-notes/{draft['id']}"
    sheet = _open(page)
    page.locator("[data-invoice-credits]").get_by_role("button", name=re.compile("Draft credit note")).click()
    edit, save = sheet.get_by_role("button", name="Edit", exact=True), sheet.locator("[data-credit-save]")
    said, quantity = sheet.locator("[data-credit-error]"), sheet.get_by_label(re.compile("^How many to credit"))
    edit.click()
    assert shop.client.patch(url, json={"line_items": [_credit_line(shop, quantity=3)]}).status_code == 200
    sheet.get_by_label("Reference (optional)").fill("Broken in transit")
    save.click()
    expect(said).to_contain_text("Someone changed the lines while you had it open. Nothing was saved.")
    expect(quantity).to_have_value(re.compile(r"^3(\.0+)?$"))
    save.click()
    expect(sheet.locator("[data-credit-totals]")).to_contain_text("$34.50")  # theirs
    expect(sheet).to_contain_text("Reference Broken in transit")

    edit.click()
    assert shop.client.patch(url, json={"line_items": [_credit_line(shop, quantity=1)]}).status_code == 200
    quantity.fill("2")
    save.click()
    if shots := os.environ.get("CREDIT_SHOTS"):
        page.wait_for_timeout(1000)
        for theme in ("light", "dark"):
            page.evaluate("theme => document.documentElement.setAttribute('data-spa-theme', theme)", theme)
            page.wait_for_timeout(300)
            page.screenshot(path=f"{shots}-{size[0]}-{theme}.png")
    expect(said).to_contain_text("Their lines come to $11.50. Save again to use your lines, or cancel to keep theirs.")
    expect(said).to_be_in_viewport()
    expect(quantity).to_have_value("2")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    assert shop.client.get(url).get_json()["credit_note"]["total"] == 11.5

    page.on("dialog", lambda dialog: dialog.accept())
    sheet.get_by_role("button", name="Cancel", exact=True).click()
    expect(sheet.locator("[data-credit-totals]")).to_contain_text("$11.50")  # theirs, without opening it again


def test_a_quantity_that_no_longer_fits_can_be_taken_out(page, shop):
    """Every bottle was credited by another note since: the draft's own quantity must not be stuck in the form."""
    invoice = _sold(shop, quantity=3)
    draft = _credit(shop, invoice, [_credit_line(shop, quantity=2)])
    _approve(shop, _credit(shop, invoice, [_credit_line(shop, quantity=3, unit_amount="1")]))
    sheet = _open(page)
    page.locator("[data-invoice-credits]").get_by_role("button", name=re.compile("Draft credit note")).click()
    sheet.get_by_role("button", name="Edit", exact=True).click()
    quantity = sheet.get_by_label(re.compile("^How many to credit"))
    expect(quantity).to_have_value(re.compile(r"^2(\.0+)?$"))
    expect(quantity).to_be_enabled()
    quantity.fill("")
    sheet.get_by_role("button", name=re.compile("Add another amount")).click()
    expect(sheet.locator('[data-field="desc"]').last).to_be_focused()  # or it takes the cursor from the next field
    sheet.locator('[data-field="desc"]').fill("Late")
    sheet.locator('[data-field="price"]').fill("5")
    sheet.locator("[data-credit-save]").click()
    expect(sheet.locator("[data-credit-totals]")).to_contain_text("$5.75")
    saved = shop.client.get(f"/api/crm/credit-notes/{draft['id']}").get_json()["credit_note"]
    assert [line["description"] for line in saved["line_items"]] == ["Late"]
