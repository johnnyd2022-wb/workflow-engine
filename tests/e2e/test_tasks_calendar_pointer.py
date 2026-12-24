"""The Tasks page calendar answers a mouse, a finger and the keyboard, and a drag moves it without choosing a day."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e

DAY = ".core-tasks__cal-day"


@pytest.fixture
def calendar(logged_in_page):
    page = logged_in_page
    page.goto("/core/tasks")
    page.locator(DAY).first.wait_for()
    page.wait_for_load_state("networkidle")
    return page


def _middle(page):
    """The day in the middle of the strip, by its date, and the point on screen to press."""
    iso, x, y = page.evaluate(
        """() => {
          const box = document.querySelector('.core-tasks__cal-strip').getBoundingClientRect();
          const day = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2)
            ?.closest('[data-cal-day]') || [...document.querySelectorAll('[data-cal-day]')].find((d) => {
              const b = d.getBoundingClientRect(); return b.left > box.left + box.width / 2; });
          const b = day.getBoundingClientRect();
          return [day.dataset.calDay, b.left + b.width / 2, b.top + b.height / 2];
        }"""
    )
    return page.locator(f"[data-cal-day='{iso}']"), x, y


def _scroll(page) -> float:
    return page.locator(".core-tasks__cal-strip").evaluate("strip => strip.scrollLeft")


def test_a_mouse_click_chooses_a_day_and_a_second_click_clears_it(calendar):
    page = calendar
    day, x, y = _middle(page)
    page.mouse.click(x, y)
    expect(page.locator(f"{DAY}.active")).to_have_count(1)
    assert "active" in day.get_attribute("class")
    expect(page.locator(".core-tasks__selected-date")).to_be_visible()
    page.mouse.click(x, y)
    expect(page.locator(f"{DAY}.active")).to_have_count(0)


def test_a_drag_moves_the_strip_and_chooses_nothing(calendar):
    page = calendar
    _day, x, y = _middle(page)
    before = _scroll(page)
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x - 60, y, steps=6)
    page.mouse.move(x - 100, y + 300, steps=4)  # the drag goes on outside the strip
    page.mouse.up()
    assert _scroll(page) == pytest.approx(before + 100, abs=2)
    expect(page.locator(f"{DAY}.active")).to_have_count(0)
    # Let go: moving over it again must not go on dragging.
    page.mouse.move(x, y)
    page.mouse.move(x + 60, y, steps=4)
    assert _scroll(page) == pytest.approx(before + 100, abs=2)


def test_a_press_let_go_outside_the_strip_does_not_leave_it_dragging(calendar):
    page = calendar
    _day, x, y = _middle(page)
    before = _scroll(page)
    page.mouse.move(x, y)
    page.mouse.down()
    page.mouse.move(x, y + 300)  # straight out: never a drag
    page.mouse.up()
    page.mouse.move(x, y)
    page.mouse.move(x + 60, y, steps=4)
    assert _scroll(page) == pytest.approx(before, abs=2)


def test_the_keyboard_chooses_a_day(calendar):
    page = calendar
    day, _x, _y = _middle(page)
    day.focus()
    page.keyboard.press("Enter")
    expect(page.locator(f"{DAY}.active")).to_have_count(1)


def test_a_tap_chooses_a_day(browser, storage_state_path, app_url):
    context = browser.new_context(
        base_url=app_url, ignore_https_errors=True, storage_state=storage_state_path, bypass_csp=True,
        viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True,
    )  # fmt: skip
    try:
        page = context.new_page()
        page.goto("/core/tasks")
        page.locator(DAY).first.wait_for()
        page.wait_for_load_state("networkidle")
        page.locator(".core-tasks__cal-strip").scroll_into_view_if_needed()
        _day, x, y = _middle(page)
        page.touchscreen.tap(x, y)
        expect(page.locator(f"{DAY}.active")).to_have_count(1)
    finally:
        context.close()
