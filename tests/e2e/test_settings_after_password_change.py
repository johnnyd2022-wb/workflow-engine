"""Everything else on Settings still works after a password change, with no reload (PASSWORD-CHANGE-STALE-PAGE).

A new password starts a new session. The open page used to keep the old session's CSRF token, so the next thing saved
was refused: setting up an authenticator app did nothing, and the Google forms led to an error page.
"""

from __future__ import annotations

import re
import time
import uuid

import pyotp
import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import login_through_ui
from tests.e2e.test_passkeys import (  # noqa: F401 -- fixtures
    _sign_in_with_password,
    passkey_page,
    passkey_url,
    person,
)

pytestmark = pytest.mark.e2e

NEW_PASSWORD = "Another-Pass-456!"
SETTINGS = "/core/settings#settings-security"


def _refusals(page: Page) -> list:
    seen = []
    page.on(
        "response",
        lambda r: seen.append((r.status, re.sub(r"^https?://[^/]+", "", r.url))) if r.status >= 400 else None,
    )
    return seen


def _change_password(page: Page, current: str) -> None:
    page.locator("#current-password").fill(current)
    page.locator("#new-password").fill(NEW_PASSWORD)
    page.locator("#new-password-confirm").fill(NEW_PASSWORD)
    page.locator("#password-reset-btn").click()
    expect(page.get_by_text("Password updated successfully.")).to_be_visible()


def _set_up_authenticator_app(page: Page) -> None:
    page.locator("[data-pk-choose]").get_by_role("button", name="Use an authenticator app").click()
    dialog = page.locator('[id="2fa-enrollment-modal"]')
    expect(dialog.get_by_alt_text("QR Code for 2FA Setup")).to_be_visible()
    totp = pyotp.TOTP(dialog.locator('[id="2fa-secret-text"]').inner_text().strip())
    page.locator('[id="2fa-start-verification-btn"]').click()
    page.locator('[id="2fa-verification-code-1"]').fill(totp.at(time.time()))
    page.locator('[id="2fa-verify-token1-btn"]').click()
    page.locator('[id="2fa-verification-code-2"]').fill(totp.at(time.time() + 30))
    page.locator('[id="2fa-verify-token2-btn"]').click()
    page.locator("#backup-codes-confirmed").check()
    page.locator('[id="2fa-confirm-backup-codes-btn"]').click()


def test_the_rest_of_the_page_still_saves(passkey_page: Page, person):  # noqa: F811
    page = passkey_page
    _sign_in_with_password(page, person)
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)
    page.goto(SETTINGS)
    page.wait_for_load_state("networkidle")
    refused = _refusals(page)
    _change_password(page, person["password"])

    _set_up_authenticator_app(page)
    methods = page.locator("[data-pk-methods]")
    expect(methods.get_by_role("button", name="Turn off")).to_be_visible()

    page.locator("[data-pk-nudge]").get_by_role("button", name="Add a passkey").click()
    sheet = page.locator("[data-pk-sheet]")
    sheet.locator("[data-pk-input-name]").fill("Work laptop")
    sheet.get_by_role("button", name="Continue").click()
    expect(page.locator(".pk-item")).to_contain_text("Work laptop")

    page.locator("#session-timeout-input").fill("2")
    page.locator("#save-session-timeout-btn").click()
    expect(page.locator("#session-timeout-message")).to_have_text("Session timeout updated successfully")
    page.locator('[data-settings-link="account"]').click()
    page.get_by_label("First name", exact=True).fill("Ana")
    with page.expect_response(lambda r: r.url.endswith("/auth/settings") and r.request.method == "PUT") as saved:
        page.get_by_role("button", name="Save changes").click()
    assert saved.value.status == 200
    # Not even one refusal put right by trying again.
    assert refused == []


def test_an_admin_who_must_set_up_two_factor_can_change_their_password_first(
    passkey_page: Page,  # noqa: F811
    person,  # noqa: F811
    monkeypatch,
):
    """Until they finish, the two-factor gate refuses them a fresh token, so it has to come with the new password."""
    from app.app import app
    from app.core.db import db_session
    from app.core.db.models.user import User, UserRole

    monkeypatch.setitem(app.config, "REQUIRE_ADMIN_2FA", True)
    db = db_session()
    db.query(User).filter(User.id == person["user_id"]).update({User.role: UserRole.ADMIN}, synchronize_session=False)
    db.commit()
    page = passkey_page
    _sign_in_with_password(page, person)
    page.wait_for_url(re.compile(r"/core/settings\?enroll2fa=1"), timeout=15_000)
    page.wait_for_load_state("networkidle")
    refused = _refusals(page)
    _change_password(page, person["password"])
    _set_up_authenticator_app(page)
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)
    assert [r for r in refused if r[1].startswith("/auth/")] == []


def test_settings_open_in_another_tab_catches_up(passkey_page: Page, person):  # noqa: F811
    page = passkey_page
    _sign_in_with_password(page, person)
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)
    page.goto(SETTINGS)
    other = page.context.new_page()
    other.goto(SETTINGS)
    expect(other.locator("[data-pk-choose]")).to_be_visible()
    page.wait_for_load_state("networkidle")
    _change_password(page, person["password"])
    _set_up_authenticator_app(other)
    expect(other.locator("[data-pk-methods]")).to_be_visible()
    expect(other.locator("#session-ended-notice")).to_have_count(0)


def test_the_google_forms_still_send(browser, app_url, fresh_user):
    from app.core.db import db_session
    from app.core.db.models.user import User, UserRole
    from app.core.db.models.user_identity import UserIdentity

    admin = fresh_user(role=UserRole.ADMIN)
    context = browser.new_context(base_url=app_url, ignore_https_errors=True)
    page = context.new_page()
    try:
        login_through_ui(page, admin["email"], admin["password"])
        db = db_session()
        user = db.query(User).filter_by(id=uuid.UUID(admin["user_id"])).one()
        user.two_factor_enabled = True  # after signing in: the code itself is not what this is about
        google = UserIdentity(org_id=user.org_id, user_id=user.id, provider="google", subject=uuid.uuid4().hex)
        google.email_at_link = "ana@maker.test"
        db.add(google)
        db.commit()
        page.goto("/core/settings?google=linked")
        page.wait_for_load_state("networkidle")
        _change_password(page, admin["password"])
        card = page.get_by_role("region", name="Google as the second step")
        card.get_by_label("Confirm your password").fill(NEW_PASSWORD)
        card.get_by_role("checkbox").check()
        card.get_by_role("button", name="Trust Google for @maker.test").click()
        expect(card).to_contain_text("On for @maker.test.")
    finally:
        context.close()
