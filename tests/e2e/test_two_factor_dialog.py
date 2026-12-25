"""Setting up an authenticator app without seeing the screen: every step is named, announced and reachable
from the keyboard (TWO-FACTOR-DIALOG-ARIA). Roles and names here are what a screen reader is given."""

from __future__ import annotations

import re
import time

import pyotp
import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import assert_clean_page
from tests.e2e.test_passkeys import _sign_in_with_password, passkey_page, passkey_url, person  # noqa: F401 -- fixtures

pytestmark = pytest.mark.e2e

TITLE = "Set Up Two-Factor Authentication"


@pytest.fixture
def settings(passkey_page: Page, person):  # noqa: F811
    page = passkey_page
    _sign_in_with_password(page, person)
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)
    page.goto("/core/settings#settings-security")
    page.wait_for_load_state("networkidle")
    return page


def _opener(page):
    return page.locator("[data-pk-choose]").get_by_role("button", name="Use an authenticator app")


def _open(page):
    _opener(page).focus()
    page.keyboard.press("Enter")
    dialog = page.get_by_role("dialog", name=TITLE)
    expect(dialog).to_be_visible()
    return dialog


def test_every_step_is_read_out_and_works_from_the_keyboard(settings):
    page = settings
    expect(page.get_by_role("dialog", name=TITLE)).to_have_count(0)
    dialog = _open(page)
    expect(dialog.get_by_text("Scan this QR code")).to_be_focused()
    expect(dialog.get_by_role("img", name="QR Code for 2FA Setup")).to_be_visible()
    totp = pyotp.TOTP(dialog.locator('[id="2fa-secret-text"]').inner_text().strip())

    # The rest of the page is out of reach while it is open.
    for _ in range(8):
        page.keyboard.press("Tab")
        assert page.evaluate(
            "() => document.activeElement === document.body || !!document.activeElement.closest('dialog[open]')"
        )

    dialog.get_by_role("button", name="Start Verification").press("Enter")
    first = dialog.get_by_role("textbox", name="First Code")
    expect(first).to_be_focused()
    expect(first).to_have_accessible_description(re.compile("Enter the first 6-digit code"))
    first.press("Enter")
    expect(dialog.get_by_role("alert")).to_have_text("Please enter a valid 6-digit code")
    first.fill(totp.at(time.time()))
    first.press("Enter")
    second = dialog.get_by_role("textbox", name="Second Code")
    expect(second).to_be_focused()
    expect(second).to_have_accessible_description(re.compile("Wait for a new code"))
    second.fill(totp.at(time.time() + 30))
    second.press("Enter")

    expect(dialog.get_by_text("Save Your Backup Codes")).to_be_focused()
    codes = dialog.get_by_role("list", name="Your Backup Codes:")
    assert codes.get_by_role("listitem").count() >= 8
    dialog.get_by_role("checkbox", name=re.compile("I have saved my backup codes")).press("Space")
    dialog.get_by_role("button", name="Complete Setup").press("Enter")
    expect(page.get_by_role("dialog", name=TITLE)).to_have_count(0)
    expect(page.locator("[data-pk-methods]").get_by_role("button", name="Turn off")).to_be_visible()


@pytest.mark.parametrize("how", ["Escape", "Close", "Cancel"])
def test_leaving_it_returns_to_the_button_that_opened_it(settings, how):
    page = settings
    dialog = _open(page)
    if how == "Escape":
        page.keyboard.press("Escape")
    else:
        dialog.get_by_role("button", name=how, exact=True).press("Enter")
    expect(page.get_by_role("dialog", name=TITLE)).to_have_count(0)
    expect(_opener(page)).to_be_focused()
    expect(_open(page)).to_be_visible()  # and it opens again


@pytest.mark.parametrize("size", [(390, 844), (1280, 800), (1440, 900)])
def test_it_rests_on_the_bottom_edge_and_fits(settings, size):
    page = settings
    page.set_viewport_size({"width": size[0], "height": size[1]})
    _open(page)
    page.wait_for_function(
        "() => Math.abs(document.querySelector('dialog[open]').getBoundingClientRect().bottom - innerHeight) <= 1"
    )
    assert page.evaluate(
        "() => { const d = document.querySelector('dialog[open]'); return d.scrollWidth <= d.clientWidth }"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert_clean_page(page)
