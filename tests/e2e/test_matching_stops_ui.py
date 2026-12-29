"""What a person sees when matching stops half way, and when a sale's stock waits for the next Xero sync."""

# ruff: noqa: F811 -- re-exported pytest fixtures
from __future__ import annotations

from datetime import timedelta

import pytest
from playwright.sync_api import expect
from sqlalchemy.orm import Session

from app.core.db import engine
from app.features.crm.sales_calendar import sales_today
from tests import test_sales_bize_invoices as invoices
from tests.e2e.test_sales_invoices_page import PAGE, client, page, sales_page  # noqa: F401
from tests.sales_xero_helpers import remote_contact, remote_invoice, remote_line, sync
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_matching_stops_part_way import _hold, _stop_at
from tests.test_sale_batches_locked_first import _xero_invoices, two  # noqa: F401
from tests.test_sales_overlaps import CODE, imported, sold, xero  # noqa: F401
from tests.uuid_text import visible_uuids

pytestmark = pytest.mark.e2e
db = invoices.db
shop = invoices.shop
xero_calls = invoices.xero_calls
MATCHING = "https://crm.test/crm/matching"
SIZES = pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])


def _fits(page):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert visible_uuids(page.locator("#page-content").inner_html()) == []


@SIZES
def test_a_run_that_stops_says_so_and_running_it_again_does_the_rest(page, db, two, monkeypatch, size):
    _xero_invoices(db, two, 1, 1, 1)
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto(MATCHING)
    rows, run = page.locator(".mt-row"), page.get_by_role("button", name="Re-run matching").first
    expect(rows).to_have_count(6)
    with monkeypatch.context() as patch:
        _stop_at(patch, "xi-1", after_stock_moved=True)
        run.click()
        expect(page.get_by_role("alert").first).to_contain_text(
            "Matching stopped before it finished. The 2 lines it matched are saved. Re-run matching to do the rest."
        )
    expect(rows).to_have_count(4)
    _fits(page)
    run.click()
    expect(page.locator(".mt-notice")).to_contain_text("Matching re-run: 4 matched")
    expect(rows).to_have_count(0)
    expect(page.get_by_role("alert").first).to_be_hidden()


@SIZES
def test_voiding_says_the_xero_sale_waits_for_the_next_sync(page, shop, imported, size):
    lot_id = shop.lots[1].id
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto(PAGE)
    page.locator("[data-invoices-list] .iv-item", has_text=imported.bize["invoice_number"]).click()
    sheet = page.locator("[data-invoice-sheet]")
    with Session(engine) as other:
        _hold(other, lot_id)
        sheet.get_by_role("button", name="Void", exact=True).click()
        page.locator("[data-invoice-confirm-button]").click()
        expect(sheet.locator("[data-invoice-stock-note]")).to_contain_text(
            "Stock for a Xero sale that may be the same as this one hasn't moved yet, because someone was changing it. "
            "The next Xero sync does it, or re-run matching now."
        )
    _fits(page)


@SIZES
def test_batch_matching_says_a_held_sale_still_has_its_stock(page, db, shop, xero, size):
    lot_id = shop.lots[0].id
    draft = invoices._draft(shop, invoice_date=(sales_today() - timedelta(days=10)).isoformat())
    shop.client.post(f"/api/crm/invoices/{draft['id']}/approve")
    remote = remote_contact("Corner Store")
    xero.contacts.append(remote)
    copy = remote_invoice(remote, [remote_line(CODE, 3)], invoice_number="INV-7")
    copy.reference = "PO 9"
    xero.invoices.append(copy)
    xero.connect(db, shop.org_id)
    sync(db, shop.org_id)
    with Session(engine) as other:
        _hold(other, lot_id)
        shop.client.patch(f"/api/crm/invoices/{draft['id']}", json={"reference": "PO 9"})
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto(MATCHING)
    held = page.locator("crm-held-sales")
    words = "1 held Xero sale still has stock taken for it. The next Xero sync puts it back, or re-run matching now."
    expect(held).to_contain_text(words)
    _fits(page)
    page.get_by_role("button", name="Re-run matching").first.click()
    expect(page.locator(".mt-notice")).to_be_visible()
    page.reload()
    expect(held).to_contain_text("isn’t counted yet")
    expect(held).not_to_contain_text("still has stock")
