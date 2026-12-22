"""Passkeys in a real browser (spec .agents/specs/passkeys.md, AC1, AC2, AC3, AC11, AC12, AC15; PL11, PL14, PL15).

Chromium's virtual authenticator (CDP ``WebAuthn.addVirtualAuthenticator``) stands in for Touch ID / Windows
Hello, so no real device is needed. The browser goes to ``https://localhost:<port>``, not the suite's 127.0.0.1
address: an IP address can never be a WebAuthn relying party, which is also why the relying party here is set to
``localhost`` for the in-process server.
"""

from __future__ import annotations

import re
import uuid

import pyotp
import pytest
from playwright.sync_api import Page, expect

from tests.e2e.conftest import assert_clean_page, attach_probe

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def passkey_url(app_url):
    """The app's address on localhost, with passkeys pointed at it (restored afterwards)."""
    from app.app import app
    from app.features.passkeys import config as passkey_config

    url = re.sub(r"^https://127\.0\.0\.1", "https://localhost", app_url)
    saved = {k: app.config.get(k) for k in ("PASSKEYS_ENABLED", "PASSKEY_RP_ID", "PASSKEY_RP_NAME", "PASSKEY_ORIGINS")}
    passkey_config.apply(app.config, passkey_config.validate("localhost", [url]))
    try:
        yield url
    finally:
        app.config.update(saved)


@pytest.fixture
def person():
    """A fresh org and member with a password and no 2FA, removed afterwards."""
    from app.core.db import db_session
    from app.core.db.models.organisation import Organisation
    from app.core.db.models.user import User
    from app.core.security.tenant_scope import unscoped
    from tests.e2e.conftest import purge_org
    from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory, UserFactory

    run_id = uuid.uuid4().hex[:8]
    session = db_session()
    org = OrganisationFactory(name=f"E2E Passkeys {run_id}")
    user = UserFactory(org_id=org.id, email=f"e2e-passkey-{run_id}@example.test")
    session.commit()
    record = {"email": user.email, "password": DEFAULT_TEST_PASSWORD, "user_id": user.id, "org_id": org.id}
    try:
        yield record
    finally:
        session.rollback()
        with unscoped():
            purge_org(session, org.id, user.id)
            session.query(User).filter(User.id == user.id).delete(synchronize_session=False)
            session.query(Organisation).filter(Organisation.id == org.id).delete(synchronize_session=False)
        session.commit()
        db_session.remove()


@pytest.fixture
def passkey_page(browser, passkey_url):
    context = browser.new_context(base_url=passkey_url, ignore_https_errors=True, bypass_csp=True)
    # Chromium's virtual authenticator answers a conditional (autofill) request by itself, which a person's browser
    # never does: it would sign in the moment the modal opens. Off unless a test opts in (localStorage flag).
    context.add_init_script(
        "if (window.PublicKeyCredential && localStorage.getItem('e2e-conditional') !== '1') {"
        " PublicKeyCredential.isConditionalMediationAvailable = async () => false; }"
    )
    page = context.new_page()
    attach_probe(page)
    _enable_virtual_authenticator(context, page)
    try:
        yield page
    finally:
        context.close()


def _enable_virtual_authenticator(context, page):
    cdp = context.new_cdp_session(page)
    cdp.send("WebAuthn.enable")
    cdp.send(
        "WebAuthn.addVirtualAuthenticator",
        {
            "options": {
                "protocol": "ctap2",
                "transport": "internal",
                "hasResidentKey": True,
                "hasUserVerification": True,
                "isUserVerified": True,
                "automaticPresenceSimulation": True,
            }
        },
    )


def _sign_in_with_password(page: Page, person: dict) -> None:
    page.goto("/")
    page.get_by_role("button", name="Sign In").first.click()
    expect(page.locator("#login-email")).to_be_visible()
    page.locator("#login-email").fill(person["email"])
    page.locator("#login-password").fill(person["password"])
    page.locator("#login-submit-btn").click()


def _sign_out(page: Page) -> None:
    # Sign out on the server first. Clearing cookies alone raced the page's own requests: one still
    # in flight set the session cookie again as it finished, so "/" went straight back to the
    # dashboard and there was no Sign In button (failed twice in CI on !873). Logout revokes the
    # session (FLAKE-LOGOUT-E2E), so a cookie set back afterwards signs no one in.
    page.goto("about:blank")
    assert page.request.post("/auth/logout").status == 200
    page.context.clear_cookies()


def test_passkey_enrol_sign_in_fallback_and_remove(passkey_page: Page, person: dict):
    page = passkey_page

    # No 2FA yet: signs straight in.
    _sign_in_with_password(page, person)
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)

    # Settings recommends a passkey, above the authenticator app (AC15).
    page.goto("/core/settings#settings-security")
    card = page.locator("[data-passkeys-card]")
    expect(card).to_be_visible()
    recommended = card.locator(".pk-option--recommended")
    expect(recommended).to_contain_text("Recommended")
    expect(recommended).to_contain_text("Passkey")
    options = card.locator(".pk-option").all_inner_texts()
    assert "Passkey" in options[0] and "Authenticator app" in options[1]

    # Enrol (AC1): the sheet asks for a name, the device does the rest, backup codes are shown once.
    recommended.get_by_role("button", name="Set up a passkey").click()
    sheet = page.locator("[data-pk-sheet]")
    expect(sheet).to_be_visible()
    sheet.locator("[data-pk-input-name]").fill("Work laptop")
    sheet.get_by_role("button", name="Continue").click()
    expect(sheet.get_by_role("heading", name="Save your backup codes")).to_be_visible()
    codes = sheet.locator("[data-pk-codes] li").all_inner_texts()
    assert len(codes) == 10
    sheet.get_by_role("button", name="I’ve saved them").click()
    item = card.locator(".pk-item")
    expect(item).to_have_count(1)
    expect(item).to_contain_text("Work laptop")
    expect(item).to_contain_text("Added")
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", card.inner_text()), "an id reached the card text"
    assert_clean_page(page)

    # Sign in with the passkey (AC2): offered first.
    _sign_out(page)
    _sign_in_with_password(page, person)
    expect(page.get_by_role("button", name="Use your passkey")).to_be_visible()
    expect(page.get_by_role("button", name="Use another method")).to_be_visible()
    expect(page.locator("#login-2fa-code")).to_be_hidden()
    page.get_by_role("button", name="Use your passkey").click()
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)

    # Another method (AC3): the code box, with a backup code.
    _sign_out(page)
    _sign_in_with_password(page, person)
    page.get_by_role("button", name="Use another method").click()
    expect(page.locator("#login-2fa-code")).to_be_visible()
    page.locator("#login-2fa-code").fill(codes[0])
    page.locator("#login-submit-btn").click()
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)

    # Remove the only passkey (AC11, AC12): needs the password, then 2FA is off and the choice is back.
    page.goto("/core/settings#settings-security")
    expect(card.locator(".pk-item")).to_have_count(1)
    card.get_by_role("button", name="Remove Work laptop").click()
    expect(sheet.locator("[data-pk-input-password]")).to_be_visible()
    sheet.locator("[data-pk-input-password]").fill(person["password"])
    sheet.get_by_role("button", name="Remove").click()
    expect(card.locator(".pk-option--recommended")).to_be_visible()
    expect(page.locator('[id="2fa-status-value"]')).to_have_text("Off")
    assert_clean_page(page)


def test_authenticator_only_user_gets_a_dismissible_passkey_nudge(passkey_page: Page, person: dict):
    from app.core.db import db_session
    from app.core.db.models.user import User
    from app.core.security.tenant_scope import unscoped

    page = passkey_page
    secret = pyotp.random_base32()
    session = db_session()
    with unscoped():
        user = session.query(User).filter(User.id == person["user_id"]).one()
        user.totp_secret = secret
        user.two_factor_enabled = True
    session.commit()

    _sign_in_with_password(page, person)
    # TOTP only: the modal goes straight to the code box.
    expect(page.locator("#login-2fa-code")).to_be_visible()
    expect(page.get_by_role("button", name="Use your passkey")).to_be_hidden()
    page.locator("#login-2fa-code").fill(pyotp.TOTP(secret).now())
    page.locator("#login-submit-btn").click()
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)

    page.goto("/core/settings#settings-security")
    nudge = page.locator("[data-pk-nudge]")
    expect(nudge).to_be_visible()
    expect(nudge).to_contain_text("Add a passkey")
    nudge.get_by_role("button", name="Not now").click()
    expect(nudge).to_be_hidden()
    page.reload()
    expect(page.locator("[data-passkeys-card]")).to_be_visible()
    expect(nudge).to_be_hidden()
    assert_clean_page(page)


def test_older_session_confirms_password_before_disabling_totp(passkey_page: Page, person: dict, monkeypatch):
    from app.core.db import db_session
    from app.core.db.models.user import User
    from app.core.security.tenant_scope import unscoped
    from app.features.passkeys.routes import reauth

    page = passkey_page
    page.emulate_media(reduced_motion="reduce")
    secret = pyotp.random_base32()
    db = db_session()
    with unscoped():
        user = db.query(User).filter(User.org_id == person["org_id"], User.id == person["user_id"]).one()
        user.totp_secret = secret
        user.two_factor_enabled = True
    db.commit()

    _sign_in_with_password(page, person)
    page.locator("#login-2fa-code").fill(pyotp.TOTP(secret).now())
    page.locator("#login-submit-btn").click()
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)

    monkeypatch.setattr(reauth, "signed_in_recently", lambda: False)
    page.goto("/core/settings#settings-security")
    card = page.locator("[data-passkeys-card]")
    card.locator("[data-pk-totp-off]").click()
    dialog = page.locator("[data-pk-sheet]")
    expect(dialog).to_have_css("animation-name", "none")
    dialog.get_by_role("button", name="Turn off").click()
    password = dialog.locator("[data-pk-input-password]")
    expect(password).to_be_visible()
    password.fill("wrong-password")
    dialog.get_by_role("button", name="Turn off").click()
    expect(dialog.locator("[data-pk-sheet-error]")).to_contain_text("Confirm your password")
    password.fill(person["password"])
    dialog.get_by_role("button", name="Turn off").click()
    expect(card.locator(".pk-option--recommended")).to_be_visible()
    assert_clean_page(page)


# --- Passwordless sign-in (spec "Passwordless sign-in", PL11, PL14, PL15) ---------------------------------


def _open_sign_in(page: Page) -> None:
    page.goto("/")
    page.locator("button", has_text=re.compile(r"^\s*Sign In\s*$")).first.click()
    expect(page.locator("#login-email")).to_be_visible()


def _enrol_from_settings(page: Page, name: str) -> None:
    page.goto("/core/settings#settings-security")
    card = page.locator("[data-passkeys-card]")
    card.locator(".pk-option--recommended").get_by_role("button", name="Set up a passkey").click()
    sheet = page.locator("[data-pk-sheet]")
    sheet.locator("[data-pk-input-name]").fill(name)
    sheet.get_by_role("button", name="Continue").click()
    sheet.get_by_role("button", name="I’ve saved them").click()
    expect(card.locator(".pk-item")).to_have_count(1)


def test_passwordless_sign_in_with_a_discoverable_passkey(passkey_page: Page, person: dict):
    page = passkey_page
    _sign_in_with_password(page, person)
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)
    _enrol_from_settings(page, "Laptop")
    # The virtual authenticator keeps a resident key, and Chromium reports credProps.rk (PL11, PL15).
    item = page.locator("[data-passkeys-card] .pk-item")
    expect(item).to_contain_text("Works for passwordless sign-in")
    expect(item.get_by_role("button", name=re.compile("Set up .* again"))).to_have_count(0)

    _sign_out(page)
    _open_sign_in(page)
    expect(page.locator("#login-email")).to_have_attribute("autocomplete", "username webauthn")
    button = page.get_by_role("button", name="Sign in with a passkey")
    expect(button).to_be_visible()
    # No email, no password: the passkey alone (PL14).
    assert page.locator("#login-email").input_value() == ""
    button.click()
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)
    me = page.request.get("/auth/me").json()
    assert me["user"]["email"] == person["email"]
    assert_clean_page(page)


def test_passwordless_through_the_browsers_autofill(passkey_page: Page, person: dict):
    """Conditional mediation (PL14): opening the sign-in modal starts the autofill request, and the passkey it
    returns signs in with no button press, no email and no password."""
    page = passkey_page
    _sign_in_with_password(page, person)
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)
    _enrol_from_settings(page, "Laptop")
    _sign_out(page)
    page.goto("/")
    page.evaluate("localStorage.setItem('e2e-conditional', '1')")
    page.reload()
    assert page.evaluate("PublicKeyCredential.isConditionalMediationAvailable()") is True
    page.locator("button", has_text=re.compile(r"^\s*Sign In\s*$")).first.click()
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)
    assert page.request.get("/auth/me").json()["user"]["email"] == person["email"]


def test_passwordless_with_no_passkey_says_so_and_the_password_still_works(passkey_page: Page, person: dict):
    page = passkey_page
    _open_sign_in(page)
    page.get_by_role("button", name="Sign in with a passkey").click()
    error = page.locator("#login-error")
    expect(error).to_be_visible()
    # A plain sentence that says what to do next (the browser reports "no passkey here" as cancelled/timed out).
    expect(error).to_contain_text(re.compile(r"(cancelled or timed out|didn.t work)\. Try again"))
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-", error.inner_text())
    page.locator("#login-email").fill(person["email"])
    page.locator("#login-password").fill(person["password"])
    page.locator("#login-submit-btn").click()
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)


def test_a_non_discoverable_passkey_is_offered_setting_up_again(passkey_page: Page, person: dict):
    from app.core.db import db_session
    from app.core.security.tenant_scope import unscoped
    from app.features.passkeys.models.user_passkey import UserPasskey

    page = passkey_page
    _sign_in_with_password(page, person)
    page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)
    _enrol_from_settings(page, "Old key")
    db = db_session()
    with unscoped():
        db.query(UserPasskey).filter(UserPasskey.user_id == person["user_id"]).update({"discoverable": False})
    db.commit()

    page.reload()
    card = page.locator("[data-passkeys-card]")
    item = card.locator(".pk-item")
    expect(item).to_contain_text("No passwordless sign-in yet")
    item.get_by_role("button", name="Set up Old key again for passwordless sign-in").click()
    sheet = page.locator("[data-pk-sheet]")
    expect(sheet.get_by_role("heading", name="Set up “Old key” again")).to_be_visible()
    sheet.get_by_role("button", name="Continue").click()
    expect(item).to_have_count(1)
    expect(item).to_contain_text("Old key")
    expect(item).to_contain_text("Works for passwordless sign-in")
    assert_clean_page(page)


def test_without_webauthn_the_passkey_button_is_hidden(browser, passkey_url, person: dict):
    context = browser.new_context(base_url=passkey_url, ignore_https_errors=True, bypass_csp=True)
    context.add_init_script("delete window.PublicKeyCredential;")
    page = context.new_page()
    attach_probe(page)
    try:
        _open_sign_in(page)
        expect(page.locator("#login-passwordless-btn")).to_be_hidden()
        page.locator("#login-email").fill(person["email"])
        page.locator("#login-password").fill(person["password"])
        page.locator("#login-submit-btn").click()
        page.wait_for_url(re.compile(r"/(core/)?dashboard"), timeout=15_000)
    finally:
        context.close()


def test_the_sign_in_modal_fits_a_375px_phone(browser, passkey_url):
    context = browser.new_context(
        base_url=passkey_url, ignore_https_errors=True, bypass_csp=True, viewport={"width": 375, "height": 812}
    )
    page = context.new_page()
    try:
        _open_sign_in(page)
        expect(page.get_by_role("button", name="Sign in with a passkey")).to_be_visible()
        overflow = page.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert overflow <= 0, f"the page scrolls sideways by {overflow}px"
    finally:
        context.close()


def test_customer_portal_passkey_with_strict_csp(browser, passkey_url, person):
    """Password enrolment and passkey login on a phone, including the portal-only CSRF session."""
    from app.core.db import db_session
    from app.core.security.auth_service import AuthService
    from app.features.contract_manufacturing.models.orders import ContractCustomer
    from app.features.contract_manufacturing.models.portal import PortalPrincipal
    from tests.test_contract_portal import PASSWORD

    db = db_session()
    customer = ContractCustomer(org_id=person["org_id"], name="Passkey customer")
    db.add(customer)
    db.flush()
    db.add(
        PortalPrincipal(
            org_id=customer.org_id,
            customer_id=customer.id,
            email=person["email"],
            password_hash=AuthService.hash_password(PASSWORD),
        )
    )
    customer_id = customer.id
    db.commit()
    context = browser.new_context(
        base_url=passkey_url, ignore_https_errors=True, viewport={"width": 375, "height": 812}
    )
    try:
        page = context.new_page()
        _enable_virtual_authenticator(context, page)
        page.goto(f"/portal/login?customer={customer_id}")
        page.get_by_label("Email").fill(person["email"])
        page.get_by_label("Password").fill(PASSWORD)
        page.get_by_role("button", name="Sign in", exact=True).click()
        page.locator("summary").click()
        # Adding a passkey reloads the page. Wait for that: a Sign out clicked on the old page raced the reload,
        # which then replaced the sign-in page with the signed-in one (failed in CI on !879).
        with page.expect_navigation(), page.expect_response("**/portal/api/passkeys/register") as registered:
            page.get_by_role("button", name="Add a passkey").click()
        assert registered.value.ok
        page.get_by_role("button", name="Sign out").click()
        page.get_by_role("button", name="Sign in with a passkey").click()
        expect(page.get_by_role("heading", name="Your orders")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    finally:
        context.close()


def test_staff_passkey_with_strict_csp(browser, monkeypatch):
    """Only the sign-in and passkey pages permit the nonce-bound client on the staff site."""
    import ssl
    import threading

    from werkzeug.serving import make_server

    from app.core.db import db_session
    from app.features.passkeys.models.site_credentials import AdminIdentity, AdminPasskey
    from tests.e2e.conftest import CERT_FILE, KEY_FILE, _free_port
    from tests.test_admin_site import _app, _browser, _claims, _google_sign_in

    port = _free_port()
    url = f"https://localhost:{port}"
    email = f"staff-{uuid.uuid4()}@example.org"
    app = _app(allowed_emails=frozenset({email}), google_redirect_uri=url + "/auth/google/callback")
    client = _browser(app)
    assert _google_sign_in(client, _claims(email), monkeypatch).status_code == 302
    app.config["WTF_CSRF_ENABLED"] = True
    cookie = app.config["SESSION_COOKIE_NAME"]
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(str(CERT_FILE), str(KEY_FILE))
    tls.maximum_version = ssl.TLSVersion.TLSv1_2
    server = make_server("127.0.0.1", port, app, threaded=True, ssl_context=tls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    context = browser.new_context(base_url=url, ignore_https_errors=True)
    try:
        context.add_cookies([{"name": cookie, "value": client.get_cookie(cookie).value, "url": url, "secure": True}])
        page = context.new_page()
        _enable_virtual_authenticator(context, page)
        page.goto("/passkeys")
        page.get_by_role("button", name="Add a passkey").click()
        expect(page.get_by_role("button", name="Remove passkey 1")).to_be_visible()
        page.get_by_role("button", name="Sign out").click()
        page.get_by_role("button", name="Sign in with a passkey").click()
        expect(page).to_have_url(url + "/organisations")
    finally:
        context.close()
        server.shutdown()
        thread.join(timeout=5)
        db_session().query(AdminPasskey).filter(AdminPasskey.email == email).delete()
        db_session().query(AdminIdentity).filter(AdminIdentity.email == email).delete()
        db_session().commit()
        db_session.remove()
