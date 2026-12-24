"""Signing out is always in reach: the account menu on a phone, the sidebar from 768px up (PHONE-SIGN-OUT)."""

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import assert_clean_page, attach_probe, login_through_ui

pytestmark = pytest.mark.e2e

# Phones, one held sideways, and the last width that still gets the phone layout.
PHONES = [(320, 568), (390, 844), (667, 375), (767, 900)]


@pytest.fixture
def signed_in(browser, app_url, fresh_user):
    """Someone with a session of their own, so signing out here ends nobody else's. The real CSP applies."""
    someone = fresh_user()
    context = browser.new_context(base_url=app_url, ignore_https_errors=True)
    page = context.new_page()
    attach_probe(page)
    login_through_ui(page, someone["email"], someone["password"])
    yield page
    context.close()


@pytest.mark.parametrize("width,height", PHONES)
def test_a_phone_signs_out_from_the_account_menu(signed_in, width, height):
    page = signed_in
    page.set_viewport_size({"width": width, "height": height})
    page.goto("/core/inventory/view")
    page.wait_for_load_state("networkidle")
    expect(page.locator("#sidebar-logout-btn")).to_be_hidden()
    page.get_by_role("button", name="Account menu").click()
    button = page.get_by_role("menuitem", name="Sign out")
    expect(button).to_be_visible()
    assert button.bounding_box()["height"] >= 44
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert_clean_page(page)
    button.click()
    expect(page.get_by_role("button", name="Sign In").first).to_be_visible()
    # Signed out on the server, not just sent away.
    assert page.request.get("/api/core/passkeys").status == 401


@pytest.mark.parametrize("width,height", [(768, 1024), (1280, 800), (1440, 900)])
def test_wider_screens_keep_the_one_in_the_sidebar(signed_in, width, height):
    page = signed_in
    page.set_viewport_size({"width": width, "height": height})
    page.goto("/core/dashboard")
    expect(page.locator("#sidebar-logout-btn")).to_be_visible()
    page.get_by_role("button", name="Account menu").click()
    expect(page.get_by_role("menuitem", name="Help and contact")).to_be_visible()
    expect(page.get_by_role("menuitem", name="Sign out")).to_have_count(0)
