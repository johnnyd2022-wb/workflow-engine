"""Someone limited to one site looks after their own sign-in, in a real browser (S2S-SITES-STAFF).

The real app with its CSRF checks on, and Chromium's virtual authenticator for the passkey (see test_passkeys.py).
The release gate is off in the code; it is switched on here. Set STAFF_SITE_SHOTS to a directory for screenshots.
"""

from __future__ import annotations

import os
import re

import pytest
from playwright.sync_api import Page, expect

from app.core.security import staff_site_policy, staff_site_roles, two_factor_policy
from tests.e2e.conftest import assert_clean_page
from tests.e2e.test_passkeys import _sign_in_with_password, passkey_page, passkey_url  # noqa: F401 -- fixtures
from tests.e2e.test_passkeys import person as _person  # noqa: F401 -- fixture re-export

pytestmark = pytest.mark.e2e

STOCK, ACCOUNT = re.compile(r"/core/inventory/view$"), re.compile(r"/core/settings")
SIZES = {"mobile": (390, 844), "laptop": (1280, 800), "desktop": (1440, 900)}
NEW_PASSWORD = "Another-Pass-456!"


@pytest.fixture
def person(_person, monkeypatch):  # noqa: F811
    """That person, holding a role for one site alone."""
    from app.core.db import db_session
    from app.core.db.models.org_role import OrgRole
    from app.core.db.models.org_role_site import OrgRoleSite
    from app.core.db.models.site import Site
    from app.core.db.models.user import User, UserRole

    session = db_session()
    site = Site(org_id=_person["org_id"], name="Bond store", kind="storage")
    role = OrgRole(
        org_id=_person["org_id"],
        name="Bond store staff",
        base_role="member",
        permissions=["inventory.view", "production.view"],
        site_access_mode="selected",
    )
    session.add_all([site, role])
    session.flush()
    session.add(OrgRoleSite(org_id=_person["org_id"], role_id=role.id, site_id=site.id))
    theirs = session.query(User).filter(User.id == _person["user_id"])
    theirs.update({User.role: UserRole.MEMBER, User.custom_role_id: role.id}, synchronize_session=False)
    session.commit()
    for module in (staff_site_policy, staff_site_roles):
        monkeypatch.setattr(module, "SELECTED_SITE_ROLES_ACTIVE", True)
    yield _person
    session.rollback()
    theirs.update({User.custom_role_id: None}, synchronize_session=False)
    session.commit()


@pytest.fixture
def refused(passkey_page):  # noqa: F811
    """Every request the server turned down, as (status, path)."""
    seen = []
    passkey_page.on(
        "response",
        lambda r: seen.append((r.status, re.sub(r"^https?://[^/]+", "", r.url))) if r.status >= 400 else None,
    )
    return seen


def test_they_change_their_password_add_a_passkey_and_sign_out(passkey_page: Page, person, refused):  # noqa: F811
    page = passkey_page
    _sign_in_with_password(page, person)
    page.wait_for_url(STOCK, timeout=15_000)
    # A click inside the app, not a fresh visit.
    page.locator("#sidebar a[href='/core/settings']").click()
    page.wait_for_url(ACCOUNT)
    expect(page.get_by_role("heading", name="Password", exact=True)).to_be_visible()
    card = page.locator("[data-passkeys-card]")
    expect(card).to_be_visible()
    for gone in ("Account information", "Session settings", "Appearance", "Sign-in methods"):
        expect(page.get_by_role("heading", name=gone)).to_have_count(0)
    page.wait_for_load_state("networkidle")
    assert refused == []

    page.locator("#current-password").fill(person["password"])
    page.locator("#new-password").fill(NEW_PASSWORD)
    page.locator("#new-password-confirm").fill(NEW_PASSWORD)
    page.locator("#password-reset-btn").click()
    expect(page.get_by_text("Password updated successfully.")).to_be_visible()

    # Straight on to a passkey, with no reload: the new session's token has to be fetched for that.
    card.get_by_role("button", name="Set up a passkey").click()
    sheet = page.locator("[data-pk-sheet]")
    sheet.locator("[data-pk-input-name]").fill("Bond store tablet")
    sheet.get_by_role("button", name="Continue").click()
    expect(sheet.get_by_role("heading", name="Save your backup codes")).to_be_visible()
    sheet.get_by_role("button", name="I’ve saved them").click()
    expect(card.locator(".pk-item")).to_contain_text("Bond store tablet")
    assert not [r for r in refused if r[0] != 400], refused

    page.locator("#sidebar-logout-btn").click()
    page.wait_for_url(re.compile(r"^https://localhost:\d+/(\?.*)?$"))
    _sign_in_with_password(page, {**person, "password": NEW_PASSWORD})
    page.get_by_role("button", name="Use your passkey").click()
    page.wait_for_url(STOCK, timeout=15_000)


def test_on_a_phone_they_get_there_and_sign_out(passkey_page: Page, person, refused):  # noqa: F811
    """The sidebar and its button aren't on a phone, so the account menu leads here and signs them out."""
    page = passkey_page
    page.set_viewport_size({"width": 390, "height": 844})
    _sign_in_with_password(page, person)
    page.wait_for_url(STOCK, timeout=15_000)
    page.get_by_role("button", name="Account menu").click()
    page.get_by_role("menuitem", name="Settings").click()
    page.wait_for_url(ACCOUNT)
    page.wait_for_load_state("networkidle")
    assert refused == []
    expect(page.get_by_role("heading", name="Sign out")).to_have_count(0)  # one Sign out, in the menu
    # From here a request already on its way may rightly be told they have signed out.
    page.get_by_role("button", name="Account menu").click()
    page.get_by_role("menuitem", name="Sign out").click()
    page.wait_for_url(re.compile(r"^https://localhost:\d+/(\?.*)?$"))
    page.goto("/core/settings")
    page.wait_for_url(re.compile(r"^https://localhost:\d+/(\?.*)?$"))


def test_told_to_set_up_two_factor_they_finish_and_land_on_their_stock(
    passkey_page: Page,  # noqa: F811
    person,
    refused,
    monkeypatch,
):
    """Only administrators are asked today, and none is limited to some sites. If they ever are, this is the way in."""
    monkeypatch.setattr(two_factor_policy, "two_factor_required", lambda user: user is not None)
    page = passkey_page
    _sign_in_with_password(page, person)
    page.wait_for_url(re.compile(r"/core/settings\?enroll2fa=1"), timeout=15_000)
    # Trying to walk past it comes back here.
    page.goto("/core/inventory/view")
    page.wait_for_url(re.compile(r"/core/settings\?enroll2fa=1"))
    page.locator("[data-passkeys-card]").get_by_role("button", name="Set up a passkey").click()
    sheet = page.locator("[data-pk-sheet]")
    sheet.get_by_role("button", name="Continue").click()
    expect(sheet.get_by_role("heading", name="Save your backup codes")).to_be_visible()
    assert refused == []
    sheet.get_by_role("button", name="I’ve saved them").click()
    page.wait_for_url(STOCK, timeout=15_000)
    expect(page.get_by_role("heading", name="Inventory", level=1)).to_be_visible()


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("size", SIZES)
def test_the_page_fits_and_asks_for_nothing_it_is_refused(passkey_page: Page, person, refused, size, theme):  # noqa: F811
    page = passkey_page
    page.set_viewport_size(dict(zip(("width", "height"), SIZES[size], strict=True)))
    _sign_in_with_password(page, person)
    page.wait_for_url(STOCK, timeout=15_000)
    page.evaluate("t => localStorage.setItem('spa-theme', t)", theme)
    page.goto("/core/settings")
    expect(page.locator("[data-passkeys-card]")).to_be_visible()
    expect(page.get_by_role("heading", level=1)).to_have_count(1)
    page.wait_for_load_state("networkidle")
    links = page.eval_on_selector_all("a[href^='/']", "els => els.map(e => e.getAttribute('href'))")
    assert set(links) <= {"/core", "/core/inventory/view", "/core/settings", "/pricing", "/terms", "/privacy"}, links
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    folder = os.environ.get("STAFF_SITE_SHOTS")
    if folder:
        page.screenshot(path=os.path.join(folder, f"account-{size}-{theme}.png"))
        page.screenshot(path=os.path.join(folder, f"account-{size}-{theme}-full.png"), full_page=True)
    assert refused == []
    assert_clean_page(page)
