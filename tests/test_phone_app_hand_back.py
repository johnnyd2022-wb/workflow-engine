"""The phone app starts Google and Xero sign-in, a plain browser gets the answer, the app finishes it."""

# ruff: noqa: F811 -- fixture re-exports
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest

from app.features.google_sign_in import routes as google_routes
from app.features.google_sign_in.service import validate_verified_claims
from app.utils.config_loader import config
from tests.test_compliant_routes import _admin_client, flask_app  # noqa: F401
from tests.test_google_sign_in import CLIENT_ID, _claims, world  # noqa: F401
from tests.test_xero_oauth_routes import oauth_provider  # noqa: F401

APP = {
    "User-Agent": "Mozilla/5.0 (Linux; Android 16) Chrome/140.0 Mobile Safari/537.36 BizEApp/0.4 (nz.bize.app.staging)"
}
HTTPS = {"X-Forwarded-Proto": "https"}


def _query(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def _address(response):
    """The app address on the hand-back page, split into (path, query, intent part)."""
    assert response.status_code == 200, response.get_data(as_text=True)[:200]
    assert response.headers["Cache-Control"] == "no-store"
    href = unescape(response.get_data(as_text=True).split('id="open-app" href="')[1].split('"')[0])
    address, intent = href.split("#Intent;")
    assert address.startswith("intent://finish/")
    return address.removeprefix("intent://finish").split("?")[0], _query(address), intent


def test_google_sign_in_started_in_the_app_finishes_in_the_app(world, monkeypatch):
    app, phone, users, _ = world
    asked = _query(phone.post("/auth/google/start", headers=APP).location)
    assert asked["state"].endswith(".test")

    chrome = app.test_client()
    path, query, intent = _address(
        chrome.get("/auth/google/callback", query_string={"state": asked["state"], "code": "one-time"}, headers=HTTPS)
    )
    assert (path, query) == ("/auth/google/callback", {"state": asked["state"], "code": "one-time"})
    assert intent == "scheme=bize;package=nz.bize.app.staging;end"
    with chrome.session_transaction() as s:
        assert "user_id" not in s

    claims = _claims(users[0].email, nonce=asked["nonce"])
    monkeypatch.setattr(
        google_routes, "exchange_verified_identity", lambda nonce: validate_verified_claims(claims, CLIENT_ID, nonce)
    )
    assert phone.get(path, query_string=query, headers=APP).status_code == 302
    with phone.session_transaction() as s:
        assert s["user_id"] == str(users[0].id)


def test_an_answer_the_app_did_not_ask_for_is_refused_in_the_app(world, monkeypatch):
    """Someone else's sign-in, sent to this phone, must not sign it in to their account."""
    app, phone, _, _ = world
    theirs = app.test_client()
    theirs.environ_base.update(phone.environ_base)
    state = _query(theirs.post("/auth/google/start", headers=APP).location)["state"]
    phone.post("/auth/google/start", headers=APP)
    monkeypatch.setattr(google_routes, "exchange_verified_identity", lambda nonce: pytest.fail("reached Google"))
    assert (
        phone.get("/auth/google/callback", query_string={"state": state, "code": "x"}, headers=APP).status_code == 400
    )


def test_xero_started_in_the_app_connects_in_the_app(db, flask_app, oauth_provider, monkeypatch):
    monkeypatch.setattr(type(config), "xero_client_id", "client", raising=False)
    monkeypatch.setattr(type(config), "xero_redirect_uri", "https://test.biz-e.app/crm/xero/callback", raising=False)
    _, phone = _admin_client(db, flask_app)
    state = _query(phone.get("/api/crm/xero/auth-url", headers=APP).get_json()["auth_url"])["state"]
    assert state.endswith(".test")

    path, query, _ = _address(
        flask_app.test_client().get("/crm/xero/callback", query_string={"state": state, "code": "c"}, headers=HTTPS)
    )
    assert path == "/crm/xero/callback"
    assert phone.get(path, query_string=query, headers=APP).location == "/crm/xero/select-tenant"


@pytest.mark.parametrize(
    "agent",
    ["Mozilla/5.0 Chrome/140.0", "Mozilla/5.0 BizEApp/0.4 (nz.evil.app)", "BizEApp/0.4 (nz.bize.app) Chrome/140.0"],
)
def test_anything_but_our_app_gets_an_ordinary_sign_in(world, agent):
    app, browser, _, _ = world
    state = _query(browser.post("/auth/google/start", headers={"User-Agent": agent}).location)["state"]
    assert len(state) == 43
    other = app.test_client().get("/auth/google/callback", query_string={"state": state, "code": "x"}, headers=HTTPS)
    assert other.status_code == 400


@pytest.mark.parametrize("state", ["a" * 43 + ".evil", "a" * 42 + ".app", ".app", "a" * 43 + ".app\n"])
def test_a_made_up_mark_is_not_handed_to_an_app(world, state):
    app, _, _, _ = world
    response = app.test_client().get("/auth/google/callback", query_string={"state": state}, headers=HTTPS)
    assert response.status_code == 400 and b"intent:" not in response.data


def test_the_address_cannot_be_pointed_at_another_app(world):
    app, _, _, _ = world
    code = 'x#Intent;package=nz.evil;end"><script>'
    response = app.test_client().get(
        "/auth/google/callback", query_string={"state": "a" * 43 + ".app", "code": code}, headers=HTTPS
    )
    _, query, intent = _address(response)
    assert query["code"] == code and intent == "scheme=bize;package=nz.bize.app;end"
    assert b"nz.evil;" not in response.data


@pytest.mark.parametrize("path", ["/auth/google/callback", "/crm/xero/callback"])
def test_the_answer_is_only_handed_back_over_https(world, monkeypatch, path):
    app, _, _, _ = world
    monkeypatch.setitem(app.config, "ENFORCE_HTTPS", True)
    answer = {"state": "a" * 43 + ".app", "code": "one-time"}
    chrome = app.test_client()

    plain = chrome.get(path, query_string=answer, base_url="http://localhost")
    assert plain.status_code == 301 and b"intent:" not in plain.data
    assert plain.location.startswith(f"https://localhost{path}?") and _query(plain.location) == answer

    assert _address(chrome.get(path, query_string=answer, headers=HTTPS))[0] == path
    assert _address(chrome.get(path, query_string=answer, base_url="https://localhost"))[0] == path
