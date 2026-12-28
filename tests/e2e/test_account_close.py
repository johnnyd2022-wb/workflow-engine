"""ACCOUNT-CLOSE AC14: an admin closes the account from Settings in a real browser, then reopens it.

Spec: ``wb doc ACCOUNT-CLOSE spec``. Run at phone (390) and desktop (1440) width.
"""

import re

import pyotp
import pytest
from playwright.sync_api import Page, expect

pytestmark = pytest.mark.e2e


def _admin_with_2fa(fresh_user):
    from app.core.db import db_session
    from app.core.db.models.organisation import Organisation
    from app.core.db.models.user import User, UserRole
    from app.core.security.tenant_scope import unscoped

    user = fresh_user(UserRole.ADMIN)
    secret = pyotp.random_base32()
    session = db_session()
    with unscoped():
        row = session.get(User, user["user_id"])
        row.totp_secret, row.two_factor_enabled = secret, True
        row.first_name = "Ana"
        org_name = session.get(Organisation, row.org_id).name
    session.commit()
    return user, secret, org_name


def _sign_in(page: Page, user, secret, *, lands_on):
    page.goto("/")
    page.get_by_role("button", name="Sign In").first.click()
    expect(page.locator("#login-email")).to_be_visible()
    page.locator("#login-email").fill(user["email"])
    page.locator("#login-password").fill(user["password"])
    page.locator("#login-submit-btn").click()
    expect(page.locator("#login-2fa-section")).to_be_visible()
    page.locator("#login-2fa-code").fill(pyotp.TOTP(secret).now())
    page.locator("#login-submit-btn").click()
    page.wait_for_url(lands_on, timeout=15_000)


@pytest.mark.parametrize("width,height", [(390, 844), (1440, 900)], ids=["phone", "desktop"])
def test_an_admin_closes_the_account_from_settings_and_reopens_it(page: Page, app_url, fresh_user, width, height):
    from app.core.db import db_session
    from app.core.security.tenant_scope import unscoped
    from app.features.account_closure.models import OrgClosure

    page.set_viewport_size({"width": width, "height": height})
    user, secret, org_name = _admin_with_2fa(fresh_user)
    try:
        _sign_in(page, user, secret, lands_on=re.compile(r"/(core/)?dashboard"))

        page.goto("/core/settings#settings-close")
        page.get_by_role("button", name="Close account…").click()
        sheet = page.locator("[data-ac-sheet]")
        expect(sheet).to_be_visible()
        expect(sheet.get_by_role("link", name="Download records (.zip)")).to_be_visible()
        submit = sheet.get_by_role("button", name="Close account", exact=True)
        expect(submit).to_be_disabled()

        sheet.get_by_label(re.compile("to confirm")).fill(org_name)
        sheet.get_by_label("Code from your authenticator app").fill(pyotp.TOTP(secret).now())
        expect(submit).to_be_enabled()
        submit.click()

        page.wait_for_url(re.compile(r"/\?login=1&closed=1|/$"), timeout=15_000)
        expect(page.locator("#login-error")).to_contain_text("Your account is closed")

        # An admin may still sign in, and lands on the closed-account page.
        _sign_in(page, user, secret, lands_on=re.compile(r"/account/closed"))
        expect(page.get_by_role("heading", name="This account is closed")).to_be_visible()
        page.get_by_role("button", name="Reopen account").click()
        page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)
    finally:
        session = db_session()
        session.rollback()
        with unscoped():
            session.query(OrgClosure).filter(OrgClosure.org_id == user["org_id"]).delete(synchronize_session=False)
        session.commit()


def test_the_closed_message_stays_until_the_form_is_closed(page: Page, app_url):
    """Opening the form also resets it 50 ms later, and that used to wipe the message before anyone could read it."""
    message, email = page.locator("#login-error"), page.locator("#login-email")
    page.goto("/?login=1&closed=1")
    expect(email).to_be_visible()
    page.wait_for_timeout(500)  # past the reset: checking at once would pass whenever it beat it
    expect(message).to_be_visible()
    expect(message).to_have_text("Your account is closed. An administrator can sign in within 30 days to reopen it.")

    page.locator("#loginModal [data-action=closeModal]").click()
    expect(email).to_be_hidden()
    page.get_by_role("button", name="Sign In").first.click()
    expect(email).to_be_visible()
    page.wait_for_timeout(500)
    expect(message).to_be_hidden()

    page.goto("/?login=1")
    expect(email).to_be_visible()
    page.wait_for_timeout(500)
    expect(message).to_be_hidden()


def test_a_confirmed_passkey_does_not_carry_over_when_the_sheet_is_cancelled(page: Page, app_url, fresh_user):
    """Review !878: confirm a passkey, cancel, open again: the passkey button is usable, not stuck."""
    page.set_viewport_size({"width": 390, "height": 844})
    user, secret, _org_name = _admin_with_2fa(fresh_user)
    _sign_in(page, user, secret, lands_on=re.compile(r"/(core/)?dashboard"))
    page.goto("/core/settings#settings-close")
    # Stand in for the browser's passkey prompt: nothing is sent, the sheet is only cancelled.
    page.evaluate(
        """() => { window.BizePasskeys = Object.assign(window.BizePasskeys || {}, {
             supported: () => true, assertion: async () => ({ id: 'stub' }) }); }"""
    )
    opener = page.get_by_role("button", name="Close account…")
    sheet = page.locator("[data-ac-sheet]")

    opener.click()
    passkey = sheet.locator("[data-ac-passkey]")
    passkey.click()
    expect(passkey).to_have_text("Passkey confirmed")
    expect(passkey).to_be_disabled()
    sheet.get_by_role("button", name="Cancel").click()
    expect(sheet).to_be_hidden()

    opener.click()
    expect(passkey).to_be_enabled()
    expect(passkey).to_have_text("Use a passkey instead")
    expect(sheet.get_by_label("Code from your authenticator app")).to_be_visible()
