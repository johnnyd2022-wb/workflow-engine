"""Someone starts signing in, closes the form, and the server lets them in anyway (AUDIT-SIGNIN-CLOSE).

The page has to end that sign-in before anyone else uses the browser. When it can't, it must say so and hold every
other way in. When it can, every way in must work without a reload: ending a sign-in also drops the CSRF secret."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import re
from uuid import UUID

import pyotp
import pytest
from playwright.sync_api import Page, expect

from tests.e2e.test_auth_flows import _totp_post, _two_tokens
from tests.e2e.test_passkeys import _enable_virtual_authenticator, _sign_out, passkey_page, passkey_url  # noqa: F401

pytestmark = pytest.mark.e2e
DASHBOARD = re.compile(r"/(core/)?dashboard")
WARNING = "We couldn’t sign the last person out"


def _fill(page: Page, user: dict) -> None:
    page.get_by_role("button", name="Sign In").first.click()
    page.locator("#login-email").fill(user["email"])
    page.locator("#login-password").fill(user["password"])


def _leave_while_checking(page: Page, user: dict):
    """Close the form while the password is being checked. Returns what lets the server's answer through."""
    page.goto("/")
    _fill(page, user)
    held = []
    page.route("**/auth/login", lambda route: held.append(route), times=1)
    with page.expect_request("**/auth/login"):
        page.locator("#login-submit-btn").click()
    page.keyboard.press("Escape")
    expect(page.locator("#loginModal")).to_be_hidden()
    return held[0].continue_


def _fail(page: Page, url: str, times: int, how: str = "503") -> list:
    """The first ``times`` requests to ``url`` fail. Returns every request made to it."""
    asked = []

    def answer(route):
        asked.append(route.request.url)
        if len(asked) > times:
            route.continue_()
        elif how == "503":
            route.fulfill(status=503, body="Down for a deploy")
        else:
            route.abort()

    page.route(url, answer)
    return asked


def _who(page: Page) -> str | None:
    return (page.request.get("/auth/me").json()["user"] or {}).get("email")


def _warning(page: Page):
    return page.get_by_role("alertdialog", name=WARNING)


@pytest.mark.parametrize("how", ["503", "offline"])
def test_a_failed_sign_out_is_said_and_stays_until_it_works(page: Page, fresh_user, how):
    user = fresh_user()
    answer = _leave_while_checking(page, user)
    asked = _fail(page, "**/auth/logout", 2, how)
    answer()
    warning = _warning(page)
    expect(warning).to_be_visible()
    expect(warning).to_contain_text("could still be open in this browser")
    for _ in range(3):
        page.keyboard.press("Escape")
    expect(warning).to_be_visible()
    assert page.evaluate("document.activeElement.closest('dialog') !== null"), "the page behind can still be used"

    warning.get_by_role("button", name="Try again").dblclick()
    expect(warning).to_contain_text("That didn’t work either")
    assert len(asked) == 2, "a double click tried twice"
    assert _who(page) == user["email"]

    warning.get_by_role("button", name="Try again").click()
    expect(warning).to_be_hidden()
    assert _who(page) is None
    page.goto("/dashboard")
    assert not DASHBOARD.search(page.url)


def test_a_sign_out_that_changed_nothing_is_not_taken_for_one(page: Page, fresh_user):
    """A 200 that never reached the app, from a proxy or a captive portal, leaves the person signed in."""
    answer = _leave_while_checking(page, fresh_user())
    page.route("**/auth/logout", lambda route: route.fulfill(status=200, body="{}"), times=1)
    answer()
    expect(_warning(page)).to_be_visible()
    _warning(page).get_by_role("button", name="Try again").click()
    expect(_warning(page)).to_be_hidden()
    assert _who(page) is None


@pytest.fixture
def google(passkey_url):
    """Google's button on, with the trip to Google itself left out. The real CSRF check still runs."""
    from app.app import app

    saved = app.config.get("GOOGLE_SIGN_IN_ENABLED"), app.view_functions["google_auth.start"]
    app.config["GOOGLE_SIGN_IN_ENABLED"] = True
    app.view_functions["google_auth.start"] = lambda: "off to Google"
    yield
    app.config["GOOGLE_SIGN_IN_ENABLED"], app.view_functions["google_auth.start"] = saved


def _turn_on_codes(page: Page, user: dict) -> str:
    page.goto("/")
    _fill(page, user)
    page.locator("#login-submit-btn").click()
    page.wait_for_url(DASHBOARD)
    secret = _totp_post(page, "enroll").json()["secret"]
    token1, token2 = _two_tokens(secret)
    assert _totp_post(page, "enable", {"token1": token1, "token2": token2}).status == 200
    _sign_out(page)
    return secret


def _add_passkey(page: Page, user: dict) -> None:
    page.goto("/")
    _fill(page, user)
    page.locator("#login-submit-btn").click()
    page.wait_for_url(DASHBOARD)
    page.goto("/core/settings#settings-security")
    page.locator("[data-passkeys-card]").get_by_role("button", name="Set up a passkey").click()
    sheet = page.locator("[data-pk-sheet]")
    sheet.locator("[data-pk-input-name]").fill("Laptop")
    sheet.get_by_role("button", name="Continue").click()
    sheet.get_by_role("button", name="I’ve saved them").click()
    _sign_out(page)


@pytest.mark.parametrize("sign_out", ["works", "fails first"])
@pytest.mark.parametrize("way", ["password", "code", "passkey", "google", "sign up", "invite"])
def test_the_next_person_gets_in_every_way(passkey_page, fresh_user, google, db, purge_after, way, sign_out):
    page, first, second = passkey_page, fresh_user(), fresh_user()
    secret = _turn_on_codes(page, second) if way == "code" else None
    if way == "passkey":
        _add_passkey(page, second)
    answer = _leave_while_checking(page, first)
    _fail(page, "**/auth/logout", 0 if sign_out == "works" else 1)
    sent = []
    ways_in = re.compile(r"/auth/(login|signup|logout|google/start|passkey/.*)$")
    page.on("request", lambda r: sent.append(r.url) if r.method == "POST" and ways_in.search(r.url) else None)

    # They start while the first answer is still on its way.
    if way in ("password", "code"):
        _fill(page, second)
        page.locator("#login-submit-btn").dblclick()
    elif way == "passkey":
        page.get_by_role("button", name="Sign In").first.click()
        page.get_by_role("button", name="Sign in with a passkey").dblclick()
    elif way == "google":
        page.get_by_role("button", name="Sign In").first.click()
        page.get_by_role("button", name="Sign in with Google").dblclick()
    elif way == "sign up":
        email = f"left-{first['org_id'][:8]}@example.test"
        purge_after(email)
        page.evaluate("window.openModal('signupModal')")
        page.locator("#signup-org-name").fill(f"E2E Left {first['org_id'][:8]}")
        page.locator("#signup-email").fill(email)
        page.locator("#signup-password").fill("Test-Passw0rd!1")
        page.locator("#signup-password-confirm").fill("Test-Passw0rd!1")
        page.locator("#signupForm button[type=submit]").click()
        second = {"email": email}
    page.wait_for_timeout(300)
    assert sent == [], "the next sign-in didn't wait"

    with page.expect_response("**/auth/logout"):
        answer()
    if sign_out == "fails first":
        expect(_warning(page)).to_be_visible()
        page.wait_for_timeout(300)
        assert [url.rsplit("/", 1)[1] for url in sent] == ["logout"], "the next sign-in went ahead anyway"
        _warning(page).get_by_role("button", name="Try again").click()
        expect(_warning(page)).to_be_hidden()

    if way == "google":
        expect(page.get_by_text("off to Google")).to_be_visible()
        assert len([url for url in sent if url.endswith("/google/start")]) == 1
        assert _who(page) is None
        return
    if way == "invite":
        page.wait_for_load_state("networkidle")
        second = _invited(page, db, first)
        page.locator("#login-submit-btn").click()
    if way == "code":
        page.locator("#login-2fa-code").fill(pyotp.TOTP(secret).now())
        page.locator("#login-submit-btn").click()
    page.wait_for_url(DASHBOARD, timeout=15_000)
    assert _who(page) == second["email"]


def _invited(page: Page, db, first: dict) -> dict:
    """Accept an invitation, then come back to the sign-in form as the page suggests."""
    from app.core.security.people import issue_invite
    from tests.factories import UserFactory

    email = f"invited-{first['org_id'][:8]}@example.test"
    user = UserFactory(org_id=UUID(str(first["org_id"])), email=email, is_active=False)
    token = issue_invite(user)
    db.commit()
    page.goto(f"/invite/{token}")
    page.locator("[name=password]").fill("Test-Passw0rd!1")
    page.locator("[name=password_confirm]").fill("Test-Passw0rd!1")
    page.locator("form button[type=submit]").last.click()
    page.locator("[data-invite-done] a").click()
    page.locator("#login-email").fill(email)
    page.locator("#login-password").fill("Test-Passw0rd!1")
    return {"email": email}


def test_leaving_the_code_step_keeps_passkeys_working(passkey_page, fresh_user):
    """Closing the form at the code step drops the CSRF secret too, and can fail in the same way."""
    page, first, second = passkey_page, fresh_user(), fresh_user()
    _turn_on_codes(page, first)
    _add_passkey(page, second)
    page.goto("/")
    _fill(page, first)
    page.locator("#login-submit-btn").click()
    expect(page.locator("#login-2fa-section")).to_be_visible()
    _fail(page, "**/auth/2fa/cancel", 1)
    page.keyboard.press("Escape")
    expect(_warning(page)).to_be_visible()
    _warning(page).get_by_role("button", name="Try again").click()
    expect(_warning(page)).to_be_hidden()
    page.get_by_role("button", name="Sign In").first.click()
    page.get_by_role("button", name="Sign in with a passkey").click()
    page.wait_for_url(DASHBOARD, timeout=15_000)
    assert _who(page) == second["email"]
