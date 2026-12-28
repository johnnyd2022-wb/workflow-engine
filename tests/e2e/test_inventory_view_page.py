"""The Inventory page (/core/inventory/view): the stock table loads on every visit, filters
narrow it, and a line opens in the side panel with its details, history and edit form."""

import os
import re
from datetime import date, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from playwright.sync_api import expect

from app.core.db.models.user import UserRole
from tests.e2e.conftest import assert_clean_page, attach_probe, login_through_ui
from tests.factories import InventoryItemFactory

pytestmark = pytest.mark.e2e


@pytest.fixture
def stocked_page(browser, app_url, fresh_user, db):
    """An admin's page on an org holding four lines: two raw lots of one product (one expired,
    one with no batch number), one more raw line, and one finished product."""
    user = fresh_user(UserRole.ADMIN)
    org_id = UUID(user["org_id"])
    today = date.today()
    InventoryItemFactory(
        org_id=org_id,
        name="Juniper berries",
        quantity="18.5",
        supplier="Davis Trading",
        supplier_batch_number="JB-2291",
        expiry_date=today + timedelta(days=300),
    )
    InventoryItemFactory(
        org_id=org_id,
        name="Juniper berries",
        quantity="4",
        supplier="Davis Trading",
        expiry_date=today - timedelta(days=6),
    )
    InventoryItemFactory(
        org_id=org_id,
        name="Coriander seed",
        quantity="9",
        supplier="Moore Wilson",
        supplier_batch_number="CS-0931",
        expiry_date=today + timedelta(days=12),
    )
    InventoryItemFactory(
        org_id=org_id, name="Dry Gin 700 mL", quantity="48", unit="units", inventory_type="final_product"
    )
    db.commit()

    context = browser.new_context(base_url=app_url, ignore_https_errors=True, viewport={"width": 1440, "height": 900})
    page = context.new_page()
    attach_probe(page)
    login_through_ui(page, user["email"], user["password"])
    try:
        yield page
    finally:
        context.close()


def _rows(page):
    return page.locator("#inv-view-tbody tr")


def test_stock_loads_again_after_leaving_and_returning_by_boosted_links(stocked_page):
    """[REGRESSION] The page's script ran once per browser session, so a second boosted visit
    swapped in a fresh, empty page that stayed on "Loading" until a full refresh."""
    page = stocked_page
    page.goto("/core/inventory/view")
    expect(_rows(page)).to_have_count(4)

    for _ in range(2):
        page.get_by_role("link", name="Live inventory", exact=True).click()
        expect(page.locator(".workspace-header h1")).to_have_text("Live inventory")
        page.get_by_role("link", name="Back to inventory", exact=True).click()
        expect(page.locator(".workspace-header h1")).to_have_text("Inventory")
        expect(_rows(page)).to_have_count(4)
        expect(page.locator("#inv-view-count")).to_have_text("4 lines on hand")
    assert_clean_page(page)


def test_search_and_filters_narrow_the_table_and_clear_restores_it(stocked_page):
    """[REGRESSION] Typing in Search threw a ReferenceError and left the table unfiltered."""
    page = stocked_page
    page.goto("/core/inventory/view")
    expect(_rows(page)).to_have_count(4)

    page.get_by_role("searchbox", name="Search inventory").fill("coriander")
    expect(_rows(page)).to_have_count(1)
    expect(page.get_by_role("row", name=re.compile("Coriander seed"))).to_be_visible()
    expect(page.locator("#inv-view-count")).to_have_text("1 of 4 lines")

    page.get_by_role("button", name="Clear filters").click()
    expect(_rows(page)).to_have_count(4)

    page.get_by_label("Supplier").select_option("Davis Trading")
    expect(_rows(page)).to_have_count(2)
    page.get_by_role("button", name=re.compile("^Final")).click()
    expect(_rows(page)).to_have_count(0)
    expect(page.get_by_text("No stock matches these filters")).to_be_visible()
    page.get_by_role("button", name="Remove filter: Supplier: Davis Trading").click()
    expect(page.get_by_role("row", name=re.compile("Dry Gin 700 mL"))).to_be_visible()
    expect(_rows(page)).to_have_count(1)
    assert_clean_page(page)


def test_status_tiles_count_and_filter_the_lines_that_need_attention(stocked_page):
    page = stocked_page
    page.goto("/core/inventory/view")
    glance = page.get_by_role("region", name="At a glance")
    expect(glance.get_by_role("button", name="4 Lines on hand")).to_have_attribute("aria-pressed", "true")
    expect(glance.get_by_role("button", name="1 Expiring in 30 days")).to_be_visible()
    expect(glance.get_by_role("button", name="1 Raw, no batch number")).to_be_visible()

    glance.get_by_role("button", name="1 Expired").click()
    expect(_rows(page)).to_have_count(1)
    row = _rows(page).first
    expect(row).to_contain_text("Juniper berries")
    expect(row).to_contain_text("Expired 6 days ago")
    # The filter is in the address, so a refresh or a shared link keeps it.
    expect(page).to_have_url(re.compile(r"[?&]status=expired"))
    page.reload()
    expect(_rows(page)).to_have_count(1)
    expect(page.get_by_role("region", name="At a glance").get_by_role("button", name="1 Expired")).to_have_attribute(
        "aria-pressed", "true"
    )
    assert_clean_page(page)


def test_grouping_lots_shows_one_row_per_product_with_its_total(stocked_page):
    page = stocked_page
    page.goto("/core/inventory/view")
    expect(_rows(page)).to_have_count(4)

    page.get_by_role("button", name="Group lots").click()
    expect(_rows(page)).to_have_count(3)
    group = page.get_by_role("row", name=re.compile("Juniper berries"))
    expect(group).to_contain_text("2 lots")
    expect(group).to_contain_text("22.5")

    group.get_by_role("button", name="Juniper berries").click()
    expect(_rows(page)).to_have_count(5)
    expect(page.get_by_role("row", name=re.compile("Batch JB-2291"))).to_be_visible()
    assert_clean_page(page)


def test_a_line_opens_in_the_side_panel_and_escape_returns_to_the_table(stocked_page):
    page = stocked_page
    page.goto("/core/inventory/view")
    opener = page.get_by_role("row", name=re.compile("Coriander seed")).get_by_role("button", name="Coriander seed")
    opener.click()

    panel = page.get_by_role("dialog", name="Coriander seed")
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("Moore Wilson")
    expect(panel).to_contain_text("CS-0931")
    expect(panel).to_contain_text("12 days left")
    expect(panel.locator(".inv-audit-timeline__item")).to_have_count(1)
    expect(page).to_have_url(re.compile(r"[?&]item="))

    page.keyboard.press("Escape")
    expect(panel).to_be_hidden()
    expect(opener).to_be_focused()
    expect(page).not_to_have_url(re.compile(r"[?&]item="))
    assert_clean_page(page)


def test_saving_an_edit_from_the_panel_updates_the_row_without_a_refresh(stocked_page):
    """[REGRESSION] The after-save hook called a function it could not see, so the table kept
    showing the old quantity until the page was reloaded."""
    page = stocked_page
    page.goto("/core/inventory/view")
    row = page.get_by_role("row", name=re.compile("Coriander seed"))
    row.get_by_role("button", name="Coriander seed").click()
    page.get_by_role("dialog", name="Coriander seed").get_by_role("button", name="Edit this line").click()

    sheet = page.get_by_role("dialog", name="Edit item")
    sheet.get_by_label("Quantity").fill("6.5")
    sheet.get_by_role("button", name="Save changes").click()

    expect(row.locator(".inv-qty")).to_have_text("6.5")
    panel = page.get_by_role("dialog", name="Coriander seed")
    expect(panel.locator(".inv-drawer__qty")).to_contain_text("6.5")
    expect(panel.locator(".inv-audit-timeline__item")).to_have_count(2)
    assert_clean_page(page)


def test_the_table_becomes_a_list_on_a_phone_without_sideways_scrolling(stocked_page):
    page = stocked_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/core/inventory/view")
    expect(_rows(page)).to_have_count(4)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")

    _rows(page).first.get_by_role("button").click()
    panel = page.get_by_role("dialog", name="Coriander seed")
    expect(panel).to_be_visible()
    panel.evaluate("el => Promise.all(el.getAnimations().map(a => a.finished))")
    box = panel.bounding_box()
    assert box["x"] == 0 and round(box["width"]) == 390
    assert_clean_page(page)


@pytest.mark.parametrize("width,height", [(1440, 900), (1280, 800), (390, 844)])
def test_the_edit_sheet_follows_the_dark_theme(stocked_page, width, height):
    """[REGRESSION] The sheet hangs off <body>, outside the element that carries the dark palette, so it was a
    white panel on a dark page. Set EDIT_SHEET_SHOTS to a directory for screenshots of both themes."""
    page = stocked_page
    page.set_viewport_size({"width": width, "height": height})
    page.goto("/core/inventory/view")
    # Relative luminance behind each part of the sheet, and the contrast of its text against that.
    measure = """nodes => {
      const parse = c => c.match(/[\\d.]+/g).map(Number);
      const light = c => { const [r, g, b] = c.map(v => (v /= 255) <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
        return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
      return nodes.map(node => {
        let behind = node;
        while (behind.parentElement && parse(getComputedStyle(behind).backgroundColor)[3] === 0) behind = behind.parentElement;
        const back = light(parse(getComputedStyle(behind).backgroundColor).slice(0, 3));
        const text = light(parse(getComputedStyle(node).color).slice(0, 3));
        return { name: node.id || node.className, back, ratio: (Math.max(back, text) + 0.05) / (Math.min(back, text) + 0.05) };
      });
    }"""
    for theme in ("light", "dark"):
        page.evaluate("theme => localStorage.setItem('spa-theme', theme)", theme)
        page.goto("/core/inventory/view")
        _rows(page).filter(has_text="Dry Gin").click()
        page.locator(".inv-drawer .inv-adj-btn").click()
        sheet = page.get_by_role("dialog", name="Edit item")
        sheet.locator("#inv-e-qty").fill("")
        sheet.get_by_role("button", name="Save changes").click()
        expect(sheet.get_by_role("alert")).to_have_text("A valid quantity is required.")
        page.wait_for_timeout(400)  # the sheet slides in
        if shots := os.environ.get("EDIT_SHEET_SHOTS"):
            page.screenshot(path=str(Path(shots) / f"edit-{width}-{theme}.png"))
        parts = page.locator(
            ".inv-edit-title, .inv-edit-label, .inv-edit-input, .inv-edit-msg, .inv-edit-cancel, .inv-edit-save"
        ).evaluate_all(measure)
        assert len(parts) > 15
        surfaces = [part for part in parts if "save" not in part["name"]]
        assert [part for part in surfaces if (part["back"] < 0.2) is not (theme == "dark")] == []
        assert theme == "light" or [part for part in parts if part["ratio"] < 4.5] == []
    assert_clean_page(page)


def _sell(db, name, quantity):
    """A sale recorded somewhere else while this page is open."""
    from app.core.db.models.inventory_item import InventoryItem
    from app.core.db.repositories.inventory_repo import InventoryRepository

    lot = db.query(InventoryItem).filter(InventoryItem.name == name).order_by(InventoryItem.created_at.desc()).first()
    InventoryRepository(db).consume_final_product_lot(lot.org_id, lot.id, quantity)

    def now():
        db.expire_all()
        return db.get(InventoryItem, lot.id)

    return now


def _open_edit(page):
    page.goto("/core/inventory/view")
    _rows(page).filter(has_text="Dry Gin").click()
    page.locator(".inv-drawer .inv-adj-btn").click()
    return page.get_by_role("dialog", name="Edit item")


def test_saving_a_supplier_keeps_a_sale_made_since_the_sheet_opened(stocked_page, db):
    """[REGRESSION] The sheet sent every field back, so this put the 46 sold bottles back in stock."""
    page = stocked_page
    sheet = _open_edit(page)
    lot = _sell(db, "Dry Gin 700 mL", "46")
    sheet.locator("#inv-e-supplier").fill("New supplier")
    with page.expect_request(lambda r: r.method == "PUT") as sent:
        sheet.get_by_role("button", name="Save changes").click()
    assert sent.value.post_data_json == {"supplier": "New supplier"}
    expect(page.locator("body")).not_to_have_class(re.compile("inv-edit-open"))
    assert (lot().quantity, lot().supplier) == (2, "New supplier")
    assert_clean_page(page)


@pytest.mark.parametrize("choice", ["keep", "save again"])
def test_a_typed_quantity_asks_when_the_stock_moved_since(stocked_page, db, choice):
    page = stocked_page
    sheet = _open_edit(page)
    lot = _sell(db, "Dry Gin 700 mL", "46")
    sheet.locator("#inv-e-supplier").fill("New supplier")
    sheet.locator("#inv-e-qty").fill("47")
    sheet.get_by_role("button", name="Save changes").click()
    expect(sheet.get_by_role("alert")).to_have_text(
        "This had 48 units when you opened it and has 2 units now. Nothing was saved yet. "
        "Save again to make it 47 units."
    )
    assert (lot().quantity, lot().supplier) == (2, None)
    expect(sheet.locator("#inv-e-supplier")).to_have_value("New supplier")
    expect(sheet.locator("#inv-e-qty")).to_have_value("47")
    expect(sheet.get_by_role("button", name="Keep 2 units")).to_be_in_viewport(ratio=1)
    if shots := os.environ.get("EDIT_SHEET_SHOTS"):
        page.wait_for_timeout(400)  # the sheet slides in
        for theme in ("light", "dark"):
            page.evaluate("theme => { document.documentElement.dataset.spaTheme = theme; }", theme)
            for width, height in ((1440, 900), (1280, 800), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                sheet.get_by_role("alert").evaluate("el => el.scrollIntoView({ block: 'center' })")
                page.wait_for_timeout(300)
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                page.screenshot(path=str(Path(shots) / f"moved-{width}-{theme}.png"))
    if choice == "keep":
        sheet.get_by_role("button", name="Keep 2 units").click()
        expect(sheet.locator("#inv-e-qty")).to_have_value("2")
    sheet.get_by_role("button", name="Save changes").click()
    expect(page.locator("body")).not_to_have_class(re.compile("inv-edit-open"))
    assert (lot().quantity, lot().supplier) == (2 if choice == "keep" else 47, "New supplier")


def test_the_page_can_be_used_after_the_sheet_is_cancelled(stocked_page):
    """[REGRESSION] The sheet slid away but still counted as open, so nothing behind it could be clicked."""
    page = stocked_page
    _open_edit(page).get_by_role("button", name="Cancel").click()
    page.locator("[data-inv-drawer-close]").click(timeout=5000)
    _rows(page).filter(has_text="Coriander").click(timeout=5000)
    expect(page.locator("#inv-drawer-title")).to_contain_text("Coriander")


class _Held:
    """The next save's reply, kept back until ``release``."""

    def __init__(self, page):
        self.page, self.route = page, None
        page.route("**/api/core/inventory/*", self._hold)

    def _hold(self, route):
        if route.request.method == "PUT" and self.route is None:
            self.route = route
        else:
            route.continue_()

    def release(self):
        with self.page.expect_response(lambda r: r.request.method == "PUT") as reply:
            self.route.continue_()
        reply.value.finished()
        self.page.wait_for_timeout(200)  # let the page's own handling of the reply run
        return reply.value.status


def _save_and_leave(page, sheet, field, text):
    """Save, then close the sheet before the reply comes."""
    held = _Held(page)
    sheet.locator(field).fill(text)
    sheet.get_by_role("button", name="Save changes").click()
    expect(sheet.get_by_role("button", name="Saving…")).to_be_visible()
    sheet.get_by_role("button", name="Cancel").click()
    return held


def _open_again(page, name):
    page.locator("[data-inv-drawer-close]").click()
    _rows(page).filter(has_text=name).click()
    page.locator(".inv-drawer .inv-adj-btn").click()
    return page.get_by_role("dialog", name="Edit item")


@pytest.mark.parametrize("next_batch", ["Dry Gin", "Coriander"])
def test_a_late_refusal_does_not_reach_the_sheet_opened_since(stocked_page, db, next_batch):
    """[REGRESSION] It replaced what that sheet had shown, so the next save there could put sold stock back."""
    page = stocked_page
    sheet = _open_edit(page)
    lot = _sell(db, "Dry Gin 700 mL", "46")
    held = _save_and_leave(page, sheet, "#inv-e-qty", "47")
    sheet = _open_again(page, next_batch)
    opened_at = sheet.locator("#inv-e-qty").input_value()
    assert held.release() == 409
    expect(sheet.get_by_role("alert")).to_have_text("")
    expect(sheet.get_by_role("button", name=re.compile("^Keep"))).to_have_count(0)
    expect(sheet.locator("#inv-e-qty")).to_have_value(opened_at)
    sheet.locator("#inv-e-supplier").fill("New supplier")
    with page.expect_request(lambda r: r.method == "PUT") as sent:
        sheet.get_by_role("button", name="Save changes").click()
    assert sent.value.post_data_json == {"supplier": "New supplier"}
    expect(page.locator("body")).not_to_have_class(re.compile("inv-edit-open"))
    assert lot().quantity == 2


def test_a_late_save_does_not_close_the_sheet_opened_since(stocked_page, db):
    page = stocked_page
    held = _save_and_leave(page, _open_edit(page), "#inv-e-supplier", "New supplier")
    sheet = _open_again(page, "Coriander")
    sheet.locator("#inv-e-supplier").fill("Half typed")
    assert held.release() == 200
    expect(page.locator("body")).to_have_class(re.compile("inv-edit-open"))
    expect(sheet.locator("#inv-e-supplier")).to_have_value("Half typed")


def test_a_late_failure_does_not_reach_the_sheet_opened_since(stocked_page):
    page = stocked_page
    held = _save_and_leave(page, _open_edit(page), "#inv-e-supplier", "New supplier")
    sheet = _open_again(page, "Coriander")
    held.route.abort()
    page.wait_for_timeout(300)
    expect(sheet.get_by_role("alert")).to_have_text("")


@pytest.mark.parametrize(("typed", "text"), [("#inv-e-qty", "47"), ("#inv-e-unit", "cases")])
def test_a_unit_changed_since_is_shown_and_the_number_has_to_be_typed_again(stocked_page, db, typed, text):
    page = stocked_page
    sheet = _open_edit(page)
    lot = _sell(db, "Dry Gin 700 mL", "8")
    lot().unit = "bottles"
    db.commit()
    sheet.locator("#inv-e-supplier").fill("New supplier")
    sheet.locator(typed).fill(text)
    sheet.get_by_role("button", name="Save changes").click()
    expect(sheet.get_by_role("alert")).to_have_text(
        "This had 48 units when you opened it and has 40 bottles now. Nothing was saved yet. "
        "The form shows that now. Check the quantity and unit, then save again."
    )
    expect(sheet.get_by_role("button", name=re.compile("^Keep"))).to_have_count(0)
    expect(sheet.locator("#inv-e-qty")).to_have_value("40")
    expect(sheet.locator("#inv-e-unit")).to_have_value("bottles")
    if (shots := os.environ.get("EDIT_SHEET_SHOTS")) and typed == "#inv-e-qty":
        for theme in ("light", "dark"):
            page.evaluate("theme => { document.documentElement.dataset.spaTheme = theme; }", theme)
            for width, height in ((1440, 900), (1280, 800), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_timeout(400)
                sheet.get_by_role("alert").evaluate("el => el.scrollIntoView({ block: 'center' })")
                page.wait_for_timeout(200)
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                page.screenshot(path=str(Path(shots) / f"unit-{width}-{theme}.png"))
    sheet.get_by_role("button", name="Save changes").click()
    expect(page.locator("body")).not_to_have_class(re.compile("inv-edit-open"))
    after = lot()
    assert (after.quantity, after.unit, after.supplier) == (40, "bottles", "New supplier")
