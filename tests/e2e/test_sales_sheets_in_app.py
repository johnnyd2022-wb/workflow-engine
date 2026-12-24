"""Reaching the invoice and credit note sheets by in-app links, again and again in one window, must not throw:
their scripts run on every visit, and a top-level ``const`` can only be declared once."""

from uuid import UUID, uuid4

import pytest
from playwright.sync_api import expect

from app.core.db import db_session
from app.features.crm.models.xero_contact import XeroContact
from tests.e2e.conftest import assert_clean_page, attach_probe, login_through_ui
from tests.e2e.test_boosted_navigation import _boost

pytestmark = pytest.mark.e2e


def _invoice_opens(page, button):
    button.click()
    sheet = page.locator("[data-invoice-sheet]")
    expect(sheet.get_by_label("Description, line 1")).to_be_visible()
    sheet.get_by_label("Quantity, line 1").fill("3")
    sheet.get_by_label("Unit price, line 1").fill("35")
    expect(page.locator("[data-invoice-totals]")).to_contain_text("$120.75")  # with GST


def test_the_invoice_sheet_works_on_every_in_app_visit_without_a_script_error(browser, app_url, fresh_user):
    user = fresh_user()
    db = db_session()
    customer = XeroContact(
        org_id=UUID(user["org_id"]), xero_contact_id=f"c-{uuid4()}", name="Harbour Bar", is_customer=True
    )
    db.add(customer)
    db.commit()
    customer_page = f"/crm/customers/{customer.id}"

    context = browser.new_context(base_url=app_url, ignore_https_errors=True, bypass_csp=True)  # as logged_in_page
    page = context.new_page()
    attach_probe(page)
    try:
        login_through_ui(page, user["email"], user["password"])
        page.evaluate("window.__sameWindow = true")
        for path in ("/crm/invoices", customer_page, "/crm/customers", "/crm/invoices"):
            _boost(page, path)
        _invoice_opens(page, page.locator("[data-new-invoice]"))
        assert page.evaluate("window.__sameWindow") is True, "a full load would hide the fault"
        assert_clean_page(page)
    finally:
        context.close()
