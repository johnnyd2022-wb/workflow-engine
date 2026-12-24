"""Being asked which site a sale ships from: approving a biz-e invoice, and on Batch matching (INVOICE-SHIPS-FROM)."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import pytest
from playwright.sync_api import expect

from tests.e2e.test_sales_invoices_page import PAGE, client, page, sales_page  # noqa: F401
from tests.test_compliant_routes import flask_app  # noqa: F401
from tests.test_sale_ships_from import _approve, two_sites  # noqa: F401
from tests.test_sales_bize_invoices import (
    PRODUCT,
    _draft,
    _line,
    xero_calls,  # noqa: F401
)
from tests.test_sales_bize_invoices import db as bize_db  # noqa: F401
from tests.test_sales_bize_invoices import shop as bize_shop  # noqa: F401
from tests.uuid_text import visible_uuids

pytestmark = pytest.mark.e2e
MATCHING = "https://crm.test/crm/matching"
SIZES = pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)], ids=["phone", "laptop", "desktop"])


@pytest.fixture
def shop(bize_shop):
    return bize_shop


def _fits(page):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert visible_uuids(page.locator("#page-content").inner_html()) == []


@SIZES
def test_approving_asks_which_site_and_takes_the_stock_from_it(page, two_sites, size):
    shop = two_sites.shop
    _draft(shop, lines=[_line(shop, quantity=3), _line(shop, quantity=7), _line(shop, quantity=23)])
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto(PAGE)
    page.locator("[data-invoices-list] .iv-item").click()
    sheet = page.locator("[data-invoice-sheet]")
    sheet.get_by_role("button", name="Approve", exact=True).click()
    ask = sheet.locator("[data-invoice-sites]")
    three, seven = (ask.get_by_label(f"{n} × {PRODUCT}") for n in (3, 7))
    expect(three.locator("option:checked")).to_have_text("Main site (5 in stock)")
    expect(seven.locator("option:checked")).to_have_text("Bond store (20 in stock)")
    expect(seven.locator("option", has_text="Main site (only 5 in stock)")).to_have_attribute("disabled", "disabled")
    expect(ask.locator("select")).to_have_count(2)
    expect(ask).to_contain_text("5 at Main site, 20 at Bond store. No one site has enough")
    _fits(page)
    three.select_option(label="Bond store (20 in stock)")
    page.locator("[data-invoice-confirm-button]").click()
    expect(sheet.locator("[data-invoice-stock-note]")).to_contain_text("1 line is waiting for")
    assert two_sites.left() == (5, 10)


@SIZES
def test_batch_matching_asks_once_for_the_whole_sale(page, two_sites, size):
    shop = two_sites.shop
    _approve(shop, _draft(shop, lines=[_line(shop, quantity=1), _line(shop, quantity=4)]))
    page.set_viewport_size({"width": size[0], "height": size[1]})
    page.goto(MATCHING)
    (row,) = page.locator(".mt-row").all()
    expect(row).to_contain_text("More than one site has stock")
    expect(row.get_by_label(f"1 × {PRODUCT}").locator("option:checked")).to_have_text("Main site (5 in stock)")
    row.get_by_label(f"4 × {PRODUCT}").select_option(label="Bond store (20 in stock)")
    _fits(page)
    row.get_by_role("button", name="Confirm sites").click()
    expect(page.get_by_role("status").filter(has_text="BZ-0001 matched to stock.")).to_be_visible()
    expect(page.get_by_text("All caught up")).to_be_visible()
    assert two_sites.left() == (4, 16)


def test_a_sale_only_both_sites_can_fill_is_split_by_batch(page, two_sites):
    shop = two_sites.shop
    _approve(shop, _draft(shop, lines=[_line(shop, quantity=23)]))
    page.goto(MATCHING)
    row = page.locator(".mt-row")
    expect(row).to_contain_text("5 at Main site, 20 at Bond store. No one site has enough, so choose the batches.")
    row.get_by_role("button", name="Choose batch").click()
    expect(row).to_contain_text("Main site · Made")
    expect(row).to_contain_text("Bond store · Made")
    row.get_by_role("button", name="Save batches").click()
    expect(page.get_by_text("All caught up")).to_be_visible()
    assert two_sites.left() == (0, 2)
