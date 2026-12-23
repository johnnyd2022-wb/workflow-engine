"""Exporting biz-e invoices from the Invoices page, in a browser (SALES-NX-EXPORT)."""

from __future__ import annotations

import csv
from datetime import timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect

from app.core.db.models.user import UserRole
from app.features.crm.sales_calendar import sales_today
from tests.costing_helpers import user_client
from tests.e2e import test_sales_invoices_page as invoices_page
from tests.test_compliant_routes import flask_app  # noqa: F401 -- fixture re-export
from tests.test_sales_bize_invoices import _draft
from tests.test_sales_overlaps import _approve

pytestmark = pytest.mark.e2e

db = invoices_page.db
shop = invoices_page.shop
xero_calls = invoices_page.xero_calls
sales_page = invoices_page.sales_page
page = invoices_page.page


@pytest.fixture
def client(db, shop):
    # Someone who only looks at sales, as an accountant with an Auditor sign-in does.
    return user_client(db, shop.app, shop.org, UserRole.AUDITOR)


@pytest.mark.parametrize("width", [1440, 390])
def test_choose_the_dates_check_the_totals_and_download(page, shop, width):
    last_month = sales_today().replace(day=1) - timedelta(days=1)
    sold = _approve(shop, _draft(shop, invoice_date=last_month.isoformat())["id"])
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(invoices_page.PAGE)
    page.get_by_role("button", name="Export").click()

    sheet = page.get_by_role("dialog", name="Export invoices for your accountant")
    expect(sheet.locator("[data-export-count]")).to_have_text("1 invoice")
    expect(sheet.get_by_label("Last day")).to_have_value(last_month.isoformat())
    expect(sheet.locator("[data-export-totals=NZD]")).to_contain_text("$34.50")
    with page.expect_download() as download:
        sheet.get_by_role("button", name="Download CSV").click()
    text = Path(download.value.path()).read_text(encoding="utf-8-sig")
    [row] = csv.DictReader(text.splitlines())
    assert (row["Number"], row["Amount incl GST"]) == (sold["invoice_number"], "34.50")
    assert download.value.suggested_filename.endswith(f"-to-{last_month.isoformat()}.csv")

    # Nothing in the dates: there is nothing to download.
    sheet.get_by_label("First day").fill("2020-01-01")
    sheet.get_by_label("Last day").fill("2020-01-31")
    expect(sheet.locator("[data-export-count]")).to_have_text("No approved biz-e invoices in these dates.")
    expect(sheet.get_by_role("button", name="Download CSV")).to_be_disabled()
    sheet.get_by_label("Last day").fill("2019-01-31")
    expect(sheet.get_by_role("alert")).to_have_text("The last day is before the first day.")
