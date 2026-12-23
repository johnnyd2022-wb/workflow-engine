"""Setting up Xero after connecting it, in the browser (SALES-NX-ONBOARD). Xero is scripted."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from app.features.crm.models.xero_invoice import XeroInvoice
from tests.e2e import test_crm_contact_sync_ui as contact_ui
from tests.e2e.test_xero_switch_ui import SITE, _books
from tests.sales_xero_helpers import sync

pytestmark = pytest.mark.e2e

db = contact_ui.db
org = contact_ui.org
user = contact_ui.user
client = contact_ui.client
sales_page = contact_ui.sales_page


@pytest.fixture
def connected(db, org, monkeypatch):
    books = _books("First Books", (3, 10, "INV-1"), (1, 2, "INV-2"))
    books.install(monkeypatch).connect(db, org.id)
    return books


def test_setup_is_left_and_finished_later(connected, sales_page, db, org):
    org_id, page = org.id, sales_page
    page.goto(f"{SITE}/crm")
    notice = page.locator("[data-xero-setup-notice]")
    expect(notice).to_contain_text("Finish setting up Xero")
    notice.get_by_role("link", name="Continue").click()
    page.wait_for_url("**/crm/xero/setup")
    expect(page.locator("[data-xu-import]")).to_contain_text("hasn’t started yet")
    finish = page.get_by_role("button", name="Finish", exact=True)
    expect(finish).to_be_disabled()

    sync(db, org_id)
    page.reload()
    expect(page.locator("[data-xu-import]")).to_contain_text("1 customer and 2 sales came in")
    expect(finish).to_be_disabled()
    where = page.locator("[data-xu-destination]")
    where.get_by_role("button", name="biz-e").click()
    expect(where.get_by_role("button", name="biz-e")).to_have_attribute("aria-pressed", "true")
    # Leave it, come back, and the answer is still there.
    page.get_by_role("link", name="Finish later").click()
    expect(notice).to_be_visible()
    notice.get_by_role("link", name="Continue").click()
    expect(where.get_by_role("button", name="biz-e")).to_have_attribute("aria-pressed", "true")
    finish.click()
    expect(page.get_by_role("heading", name="Xero is set up")).to_be_visible()
    page.get_by_role("link", name="Go to Sales").click()
    expect(page.get_by_role("heading", name="At a glance")).to_be_visible()
    expect(notice).to_have_count(0)


def test_the_invoices_page_says_why_a_sale_does_not_count(connected, sales_page, db, org):
    org_id, page = org.id, sales_page
    sync(db, org_id)
    for number, why in (("INV-1", "duplicate"), ("INV-2", "earlier")):
        db.query(XeroInvoice).filter_by(org_id=org_id, invoice_number=number).update({"overlap": why})
    db.commit()
    page.goto(f"{SITE}/crm/invoices")
    copy = page.get_by_role("button", name=re.compile("^Open INV-1 "))
    old = page.get_by_role("button", name=re.compile("^Open INV-2 "))
    expect(copy.locator(".so-badge")).to_have_text("Not counted: also in biz-e")
    expect(old.locator(".so-badge")).to_have_text("Not counted: before the start date")
    expect(old).to_have_accessible_name(re.compile("Not counted: before the start date$"))
    expect(page.locator(".so-held").first).to_contain_text("dated before")

    db.query(XeroInvoice).filter_by(org_id=org_id, invoice_number="INV-1").update({"overlap": None})
    db.commit()
    page.reload()
    expect(old.locator(".so-badge")).to_be_visible()
    expect(copy.locator(".so-badge")).to_be_hidden()
