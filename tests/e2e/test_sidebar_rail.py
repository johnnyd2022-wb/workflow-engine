"""The desktop dock can move to a side rail. Mobile always uses the bottom dock."""

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import assert_clean_page, attach_probe

pytestmark = pytest.mark.e2e

RAIL = 80


def _width(page) -> float:
    return page.evaluate("document.getElementById('sidebar').getBoundingClientRect().width")


def _wait_for_width(page, width: int) -> None:
    page.wait_for_function(
        # Exactly: the glide's last frames are within a hair of the end, and the page beside it
        # is still moving until it lands.
        "w => (w === 0 || document.getElementById('sidebar').getBoundingClientRect().width === w)"
        " && document.querySelector('.main-content').getBoundingClientRect().left === w"
        " && !document.getElementById('sidebar').classList.contains('sidebar--switching')",
        arg=width,
    )


@pytest.fixture
def desktop_page(logged_in_page):
    page = logged_in_page
    attach_probe(page)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto("/core/dashboard")
    page.evaluate("localStorage.removeItem('sidebarCollapsed')")
    page.reload()
    expect(page.locator("#sidebar")).to_be_visible()
    yield page
    page.evaluate("localStorage.removeItem('sidebarCollapsed')")


def test_the_sidebar_collapses_to_a_labelled_rail_and_gives_the_page_its_width(desktop_page):
    page = desktop_page
    sidebar = page.locator("#sidebar")
    toggle = page.get_by_role("button", name="Collapse menu")
    expect(toggle).to_have_attribute("aria-expanded", "true")
    assert page.locator("#sidebar").bounding_box()["y"] > page.viewport_size["height"] - 100
    content_before = page.locator(".main-content").bounding_box()
    assert content_before["x"] == 0
    expect(sidebar.locator(".nav-link-text")).to_have_text(["Home", "Sales", "Settings"])

    toggle.click()
    _wait_for_width(page, RAIL)

    expect(page.get_by_role("button", name="Expand menu")).to_have_attribute("aria-expanded", "false")
    content = page.locator(".main-content").bounding_box()
    assert content["x"] == RAIL and content["width"] == content_before["width"] - RAIL
    # A rail of bare icons makes people guess: every tab keeps its name, inside the rail.
    for name in ["Home", "Settings"]:
        link = sidebar.get_by_role("link", name=name, exact=True)
        expect(link).to_be_visible()
        label = link.locator(".nav-link-text")
        expect(label).to_be_visible()
        box = page.evaluate(
            "el => { const r = document.createRange(); r.selectNodeContents(el); const b = r.getBoundingClientRect(); return [b.left, b.right]; }",
            label.element_handle(),
        )
        assert box[0] >= 0 and box[1] <= RAIL, f"{name} is clipped by the rail: {box}"
    # The icon remains within the compact rail.
    icon = sidebar.get_by_role("link", name="Home", exact=True).locator("svg.nav-link-icon").bounding_box()
    assert 0 <= icon["x"] < icon["x"] + icon["width"] <= RAIL
    expect(sidebar.get_by_role("button", name="Sign out")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    assert_clean_page(page)


def test_the_choice_survives_an_in_app_visit_and_a_reload_without_flashing_open(desktop_page):
    page = desktop_page
    page.get_by_role("button", name="Collapse menu").click()
    _wait_for_width(page, RAIL)

    page.locator("#sidebar").get_by_role("link", name="Home", exact=True).click()
    page.wait_for_url("**/core/dashboard")
    page.get_by_role("tab", name="Production", exact=True).click()
    page.wait_for_url("**/core")
    assert _width(page) == RAIL
    expect(page.locator("#sidebar").get_by_role("link", name="Home", exact=True)).to_have_attribute(
        "aria-current", "page"
    )

    # On a full load the rail is in place before the page's scripts have run at all.
    page.add_init_script(
        "document.addEventListener('DOMContentLoaded', () => {"
        " window.__railAtParse = document.getElementById('sidebar').getBoundingClientRect().width; })"
    )
    page.reload()
    assert page.evaluate("window.__railAtParse") == RAIL
    expect(page.get_by_role("button", name="Expand menu")).to_have_attribute("aria-expanded", "false")

    page.get_by_role("button", name="Expand menu").focus()
    page.keyboard.press("Enter")
    _wait_for_width(page, 0)
    expect(page.locator("#sidebar .nav-link.active")).to_be_visible()
    page.reload()
    assert page.locator("#sidebar").bounding_box()["y"] > page.viewport_size["height"] - 100


def test_a_bar_pinned_beside_the_sidebar_moves_with_it(desktop_page):
    page = desktop_page
    page.goto("/core/inventory/add/manual")
    bar = page.locator(".add-inv-manual-submit-bar")
    expect(bar).to_be_visible()
    assert bar.bounding_box()["x"] == 0
    assert bar.bounding_box()["y"] + bar.bounding_box()["height"] <= page.locator("#sidebar").bounding_box()["y"]

    page.get_by_role("button", name="Collapse menu").click()
    _wait_for_width(page, RAIL)
    page.wait_for_function("document.querySelector('.add-inv-manual-submit-bar').getBoundingClientRect().left === 80")


def test_a_narrow_laptop_can_switch_from_the_dock_to_the_rail(desktop_page):
    page = desktop_page
    page.set_viewport_size({"width": 1024, "height": 800})
    page.reload()
    assert page.locator("#sidebar").bounding_box()["y"] > 700
    page.get_by_role("button", name="Collapse menu").click()
    _wait_for_width(page, RAIL)
    page.reload()
    assert _width(page) == RAIL


def test_the_phone_keeps_its_bottom_bar_whatever_was_chosen_on_a_desktop(desktop_page):
    page = desktop_page
    page.get_by_role("button", name="Collapse menu").click()
    _wait_for_width(page, RAIL)
    page.set_viewport_size({"width": 390, "height": 844})
    page.reload()
    bar = page.locator("#sidebar").bounding_box()
    assert round(bar["width"]) == 390 and bar["y"] > 700
    expect(page.locator("[data-sidebar-toggle]")).to_be_hidden()
    assert page.locator(".main-content").bounding_box()["x"] == 0
    for name in ["Home", "Settings"]:
        expect(page.locator("#sidebar").get_by_role("link", name=name, exact=True)).to_be_visible()
    expect(page.locator("#sidebar a[href='/core/settings']")).to_be_visible()
    page.get_by_role("button", name="Account menu").click()
    expect(page.locator(".bee-menu__settings")).to_be_visible()
