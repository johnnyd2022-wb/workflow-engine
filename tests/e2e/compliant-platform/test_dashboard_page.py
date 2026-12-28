"""Compliant index and the dedicated NZ Alcohol module page."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import assert_clean_page

pytestmark = pytest.mark.e2e


def test_dashboard_page_requires_auth(page, app_url):
    """An unauthenticated GET must not render the dashboard. The app's global 401 handler
    (app_factory.py:322-336) turns an unauthenticated page GET into a 302 to "/" rather
    than leaking the shell or returning the API's bare 401 JSON."""
    response = page.request.get("/compliant", max_redirects=0)
    assert response.status == 302, f"expected a 302 redirect, got {response.status}"
    location = response.headers.get("location", "")
    expected = f"{app_url.rstrip('/')}/"
    assert location in (expected, "/"), f"unexpected redirect target: {location!r}"


def test_dashboard_page_renders_for_logged_in_user(admin_page):
    """The index leads to a module-specific working surface without client errors."""
    page = admin_page
    response = page.goto("/compliant")
    assert response is not None and response.status == 200
    expect(page.get_by_role("heading", name="Compliance", exact=True)).to_be_visible()
    expect(page.get_by_role("link", name="Open overview")).to_be_visible()

    response = page.goto("/compliant/nz-alcohol")
    assert response is not None and response.status == 200
    expect(page.locator('link[href="/compliant/static/compliant.css"]')).to_have_count(1)
    # The overview's own script since the Compliance overview redesign (61928a7b).
    expect(page.locator('script[src="/compliant/static/compliance-overview.js"]')).to_have_count(1)
    expect(page.locator("[data-compliant-root]")).to_be_visible()
    expect(page.get_by_role("heading", name="Compliance", exact=True)).to_be_visible()
    expect(page.get_by_role("tab", name="Customs")).to_be_visible()

    response = page.goto("/compliant/nz-alcohol/customs")
    assert response is not None and response.status == 200
    # Records for Customs have their own view (each check has its own page and form).
    page.locator("[data-customs-records-link]").click()
    expect(page.get_by_role("heading", name="Records for Customs", exact=True)).to_be_visible()
    expect(page.locator("[data-customs-records-root]")).to_have_attribute("aria-busy", "false")
    # Product classification moved to Customs -> Settings.
    page.locator('.customs-views a[href="/compliant/nz-alcohol/customs/settings"]').click()
    expect(page.get_by_role("heading", name="Products", exact=True)).to_be_visible()
    page.locator("[data-excise-rate-form]").locator("xpath=ancestor::details").locator("summary").click()
    expect(page.get_by_role("textbox", name="Tariff item", exact=True)).to_be_visible()

    assert_clean_page(page)


@pytest.mark.parametrize("width", [390, 1280, 1440])
def test_compliance_entry_keeps_all_admin_destinations(admin_page, width):
    page = admin_page
    page.set_viewport_size({"width": width, "height": 844})
    page.goto("/compliant")
    expect(page.locator("#sidebar .active")).to_have_text("Compliance")
    cards = page.locator(".compliant-home .module-card")
    expect(cards).to_have_count(4)
    for index, suffix in enumerate(["", "/customs", "/food-safety", "/configuration"]):
        card = cards.nth(index)
        expect(card).to_have_attribute("href", "/compliant/nz-alcohol" + suffix)
        card.scroll_into_view_if_needed()
        box = card.bounding_box()
        assert 0 <= box["x"] and box["x"] + box["width"] <= width
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert_clean_page(page)
