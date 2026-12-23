"""The page on an iPhone's home screen reaches the edges, and its controls stay clear of them."""

import pytest

pytestmark = pytest.mark.e2e


def _safe_area(page, **insets):
    page.context.new_cdp_session(page).send("Emulation.setSafeAreaInsetsOverride", {"insets": insets})


def test_the_tabs_stay_above_the_home_indicator(logged_in_page):
    page = logged_in_page
    page.set_viewport_size({"width": 393, "height": 852})
    _safe_area(page, bottom=34)
    page.goto("/dashboard")
    bar = page.locator(".sidebar").bounding_box()
    tab = page.locator(".sidebar .nav-link").first.bounding_box()
    assert bar["y"] + bar["height"] == pytest.approx(852, abs=1), "the bar fills down to the edge"
    assert tab["y"] + tab["height"] <= 852 - 34


def test_held_sideways_the_page_stays_beside_the_notch(logged_in_page):
    page = logged_in_page
    page.set_viewport_size({"width": 852, "height": 393})
    _safe_area(page, left=59, right=59)
    page.goto("/dashboard")
    tab = page.locator(".sidebar .nav-link").first.bounding_box()
    content = page.locator("#page-content").bounding_box()
    header = page.locator(".main-header").bounding_box()
    assert tab["x"] >= 59
    assert content["x"] + content["width"] <= 852 - 59 + 1
    assert header["x"] + header["width"] == pytest.approx(852, abs=1)
