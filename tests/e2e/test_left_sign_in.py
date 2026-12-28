"""Someone starts signing in, closes the form, and the server lets them in anyway (AUDIT-SIGNIN-CLOSE).

The page has to end that sign-in before anyone else uses the browser. When it can't, it must say so and hold every
other way in. When it can, every way in must work without a reload: ending a sign-in also drops the CSRF secret."""

# ruff: noqa: F811 -- re-exported pytest fixtures
import re
from threading import Event
from uuid import UUID

import pyotp
import pytest
from flask import redirect, request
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


def _first(page: Page, url, answer) -> None:
    """Answer the first request to ``url`` with ``answer``; the rest go through. Not times=1: Playwright then stops
    intercepting while the page's next request is going out, and now and then that request hangs in the browser."""
    seen = []
    page.route(url, lambda route: route.continue_() if seen else (seen.append(route), answer(route)))


def _leave_while_checking(page: Page, user: dict):
    """Close the form while the password is being checked. Returns what lets the server's answer through."""
    page.goto("/")
    _fill(page, user)
    held = []
    _first(page, "**/auth/login", lambda route: held.append(route))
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
    _first(page, "**/auth/logout", lambda route: route.fulfill(status=200, body="{}"))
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


class Server:
    """What reached the app, seen from the app: the browser stops reporting a page's requests once it has gone."""

    def __init__(self):
        self.asked, self.hold, self.let_go = [], None, Event()

    def before(self):
        if request.method == "POST" and request.path.startswith("/auth/"):
            self.asked.append(request.path)

    def after(self, response):
        if self.hold and self.hold.search(request.path):
            self.let_go.wait(20)  # done, session and all, but the browser hasn't heard
        return response

    def wait_for(self, page, path):
        for _ in range(200):
            if path in self.asked:
                return
            page.wait_for_timeout(50)
        raise AssertionError(f"{path} never reached the app: {self.asked}")


@pytest.fixture
def server(app_url):
    from app.app import app

    seen = Server()
    before, after = app.before_request_funcs.setdefault(None, []), app.after_request_funcs.setdefault(None, [])
    before.insert(0, seen.before)
    after.append(seen.after)
    yield seen
    seen.let_go.set()
    before.remove(seen.before)
    after.remove(seen.after)


CLOSINGS = pytest.mark.parametrize("closing", ["Escape", "the X", "outside", "back", "leaving"])
HERE = {"Escape", "the X", "outside"}


def _close(page: Page, closing: str) -> None:
    modal = page.locator(".modal-overlay.active")
    if closing == "Escape":
        page.keyboard.press("Escape")
    elif closing == "the X":
        modal.locator("[data-action='closeModal']").first.click()
    elif closing == "outside":
        modal.click(position={"x": 5, "y": 5})
    elif closing == "back":
        page.go_back(wait_until="commit")
    else:
        page.goto("/auth/me")
    if closing in HERE:
        expect(modal).to_have_count(0)


def _start(page: Page, way: str, user: dict) -> None:
    """Press the button for one way in."""
    if way == "sign up":
        page.evaluate("window.openModal('signupModal')")
        page.locator("#signup-org-name").fill(f"E2E Left {user['email']}")
        page.locator("#signup-email").fill(user["email"])
        page.locator("#signup-password").fill("Test-Passw0rd!1")
        page.locator("#signup-password-confirm").fill("Test-Passw0rd!1")
        page.locator("#signupForm button[type=submit]").click()
    elif way == "password":
        _fill(page, user)
        page.locator("#login-submit-btn").click()
    else:
        page.get_by_role("button", name="Sign In").first.click()
        page.get_by_role("button", name="Sign in with Google" if way == "google" else "Sign in with a passkey").click()


@CLOSINGS
@pytest.mark.parametrize("way", ["sign up", "password", "passkey", "google"])
def test_closing_the_form_stops_what_was_waiting_to_be_sent(
    passkey_page, fresh_user, google, purge_after, way, closing
):
    page, first, second = passkey_page, fresh_user(), fresh_user()
    if way == "passkey":
        _add_passkey(page, second)
    if way == "sign up":
        second = {"email": f"closed-{first['org_id'][:8]}@example.test"}
        purge_after(second["email"])
    page.goto("/auth/me")  # somewhere for Back to go
    answer = _leave_while_checking(page, first)
    _start(page, way, second)
    page.wait_for_timeout(200)
    sent = []
    page.on(
        "request", lambda r: sent.append(r.url.split("/auth/")[1]) if r.method == "POST" and "/auth/" in r.url else None
    )

    _close(page, closing)
    if closing in HERE:
        with page.expect_response("**/auth/logout"):
            answer()
    page.wait_for_timeout(700)

    assert [url for url in sent if not url.startswith(("logout", "password-policy"))] == []
    assert _who(page) is None
    page.goto("/dashboard")
    assert not DASHBOARD.search(page.url)


@CLOSINGS
@pytest.mark.parametrize("way", ["sign up", "password", "code", "second passkey", "passkey"])
def test_an_answer_after_closing_signs_nobody_in(passkey_page, fresh_user, server, purge_after, way, closing):
    """The server has already said yes when the form closes: the worst moment, since the session exists."""
    page, user = passkey_page, fresh_user()
    secret = None
    if way in ("passkey", "second passkey"):
        _add_passkey(page, user)
    if way == "code":
        secret = _turn_on_codes(page, user)
    if way == "sign up":
        user = {"email": f"late-{user['org_id'][:8]}@example.test"}
        purge_after(user["email"])
    page.goto("/auth/me")  # somewhere for Back to go
    page.goto("/")
    if secret or way == "second passkey":
        _start(page, "password", user)
        expect(page.locator("#login-2fa-section")).to_be_visible()

    verdict = re.compile(r"/auth/(login|signup|verify-2fa|passkey/(passwordless/)?verify)$")
    held = []
    if closing in HERE:
        _first(page, verdict, lambda route: held.append((route, route.fetch())))
    else:
        server.hold = verdict  # a page that has gone can't be handed an answer, so the app sits on it
    server.asked.clear()
    if way == "code":
        page.locator("#login-2fa-code").fill(pyotp.TOTP(secret).now())
        page.locator("#login-submit-btn").click()
    elif way == "second passkey":
        page.get_by_role("button", name="Use your passkey").click()
    else:
        _start(page, way, user)
    for _ in range(200):
        if held or (closing not in HERE and any(verdict.search(path) for path in server.asked)):
            break
        page.wait_for_timeout(50)
    page.wait_for_timeout(300)

    _close(page, closing)
    if closing in HERE:
        route, answered = held[0]
        assert answered.ok, answered.text()
        route.fulfill(response=answered)
    else:
        server.let_go.set()
    server.wait_for(page, "/auth/logout")
    page.wait_for_timeout(700)
    if closing in HERE:
        assert not DASHBOARD.search(page.url), "a closed form still opened the app"
        expect(_warning(page)).to_be_hidden()
        said = page.get_by_text("Your account was made before you closed the form")
        expect(said).to_have_count(1 if way == "sign up" else 0)
    assert _who(page) is None
    page.goto("/dashboard")
    assert not DASHBOARD.search(page.url)


@pytest.mark.parametrize("closing", ["back", "leaving"])
def test_leaving_the_page_at_the_code_ends_that_sign_in(page: Page, fresh_user, server, closing):
    user = fresh_user()
    secret = _turn_on_codes(page, user)
    page.goto("/auth/me")  # somewhere for Back to go
    page.goto("/")
    _start(page, "password", user)
    expect(page.locator("#login-2fa-section")).to_be_visible()
    server.asked.clear()
    _close(page, closing)
    server.wait_for(page, "/auth/2fa/cancel")
    late = page.request.post("/auth/verify-2fa", data={"token": pyotp.TOTP(secret).now()})
    assert late.status in (400, 401), f"a code still finished the sign-in: {late.status}"


@pytest.mark.parametrize("left", ["at the code", "while checking"])
def test_a_cancel_that_never_reached_the_app_is_not_taken_for_one(page: Page, fresh_user, left):
    """AUTH-PENDING-CANCEL-200: a 200 from a proxy leaves the code step waiting, and the signed-out page looks the
    same with one waiting, so only the app's own answer counts."""
    user = fresh_user()
    secret = _turn_on_codes(page, user)
    if left == "at the code":
        page.goto("/")
        _start(page, "password", user)
        expect(page.locator("#login-2fa-section")).to_be_visible()
        _first(page, "**/auth/2fa/cancel", lambda route: route.fulfill(status=200, body="{}"))
        page.keyboard.press("Escape")
    else:
        answer = _leave_while_checking(page, user)
        _first(page, "**/auth/logout", lambda route: route.fulfill(status=200, body="{}"))
        answer()
    expect(_warning(page)).to_be_visible()
    _warning(page).get_by_role("button", name="Try again").click()
    expect(_warning(page)).to_be_hidden()
    late = page.request.post("/auth/verify-2fa", data={"token": pyotp.TOTP(secret).now()})
    assert late.status in (400, 401), f"a code still finished the sign-in: {late.status}"


def test_the_account_made_as_the_form_closed_can_be_signed_in_to(page: Page, purge_after, fresh_user):
    email = f"made-{fresh_user()['org_id'][:8]}@example.test"
    purge_after(email)
    page.goto("/")
    held = []
    _first(page, "**/auth/signup", lambda route: held.append(route))
    with page.expect_request("**/auth/signup"):
        _start(page, "sign up", {"email": email})
    page.keyboard.press("Escape")
    held[0].continue_()
    expect(page.get_by_text("Your account was made before you closed the form")).to_be_visible()
    assert _who(page) is None
    _start(page, "password", {"email": email, "password": "Test-Passw0rd!1"})
    page.wait_for_url(DASHBOARD, timeout=15_000)
    assert _who(page) == email


def test_only_the_sign_up_on_screen_is_sent(page: Page, fresh_user, purge_after):
    first = fresh_user()
    emails = [f"{word}-{first['org_id'][:8]}@example.test" for word in ("closed", "current")]
    purge_after(emails[1])
    answer = _leave_while_checking(page, first)
    sent = []
    page.on("request", lambda r: sent.append(r.post_data_json["email"]) if r.url.endswith("/auth/signup") else None)
    _start(page, "sign up", {"email": emails[0]})
    page.keyboard.press("Escape")
    _start(page, "sign up", {"email": emails[1]})
    answer()
    page.wait_for_url(DASHBOARD, timeout=15_000)
    assert sent == [emails[1]]
    assert _who(page) == emails[1]


@pytest.mark.parametrize("closing", ["Escape", "leaving"])
def test_a_late_answer_to_the_cancel_leaves_the_next_person_signed_in(page: Page, fresh_user, server, closing):
    """The cancel is answered only after the next person is in. With Escape the code had been right as well, so the
    page signs that person out and nothing waits for the cancel."""
    first, second = fresh_user(), fresh_user()
    secret = _turn_on_codes(page, first)
    page.goto("/")
    _start(page, "password", first)
    expect(page.locator("#login-2fa-section")).to_be_visible()
    server.hold = re.compile(r"/auth/2fa/cancel$")
    server.asked.clear()
    if closing == "Escape":
        held = []
        _first(page, "**/auth/verify-2fa", lambda route: held.append((route, route.fetch())))
        page.locator("#login-2fa-code").fill(pyotp.TOTP(secret).now())
        page.locator("#login-submit-btn").click()
        server.wait_for(page, "/auth/verify-2fa")
        page.wait_for_timeout(300)
        page.keyboard.press("Escape")
        server.wait_for(page, "/auth/2fa/cancel")
        route, answered = held[0]
        assert answered.ok, answered.text()
        route.fulfill(response=answered)
        server.wait_for(page, "/auth/logout")
    else:
        page.goto("/pricing")
        server.wait_for(page, "/auth/2fa/cancel")
        page.goto("/")

    with page.expect_response("**/auth/login"):
        _start(page, "password", second)
    server.let_go.set()
    page.wait_for_url(DASHBOARD, timeout=15_000)
    page.wait_for_timeout(700)

    assert _who(page) == second["email"]
    page.goto("/dashboard")
    assert DASHBOARD.search(page.url)


def test_google_can_be_chosen_at_the_code_step(page: Page, fresh_user, server, monkeypatch):
    """Google keeps its state in the same cookie as the code being waited for. The real start and callback run."""
    from app.app import app
    from app.features.google_sign_in import routes
    from tests.test_google_sign_in import _claims

    class Google:
        def authorize_redirect(self, uri, state, **kwargs):
            return redirect(f"/pricing?state={state}")  # any other page: this one has to go

    first, second = fresh_user(), fresh_user()
    secret = _turn_on_codes(page, first)
    monkeypatch.setitem(app.config, "GOOGLE_SIGN_IN_ENABLED", True)
    monkeypatch.setitem(app.config, "GOOGLE_REDIRECT_URI", "https://example.test/auth/google/callback")
    monkeypatch.setattr(routes, "google_client", Google)
    monkeypatch.setattr(routes, "exchange_verified_identity", lambda nonce: _claims(second["email"], hd="example.test"))
    page.goto("/")
    _start(page, "password", first)
    expect(page.locator("#login-2fa-section")).to_be_visible()
    waiting = page.context.cookies()
    server.asked.clear()

    page.get_by_role("button", name="Sign in with Google").click()
    page.wait_for_url("**/pricing?state=*")
    server.wait_for(page, "/auth/2fa/cancel")
    page.wait_for_timeout(500)
    page.goto("/auth/google/callback?code=x&state=" + page.url.split("state=")[1])

    page.wait_for_url(DASHBOARD, timeout=15_000)
    assert _who(page) == second["email"]
    page.context.clear_cookies()
    page.context.add_cookies(waiting)
    late = page.request.post("/auth/verify-2fa", data={"token": pyotp.TOTP(secret).now()})
    assert late.status == 401, "the first person's code still worked"
