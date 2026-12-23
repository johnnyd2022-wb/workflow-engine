"""Connecting Xero in a browser, and refreshing its token, against a stand-in (E2E-XERO-CONNECT).

Nothing here can reach Xero:

- The browser is sent to a sign-in page this test serves. It is on ``localhost`` while the app is on
  127.0.0.1, so coming back is a cross-site navigation, as it is from login.xero.com.
- Every server request goes through urllib3 (``requests`` and Xero's own SDK both do), and ``XeroStandIn``
  answers there. A request it has no answer for, to any host, is refused and fails the test.
"""

from __future__ import annotations

import io
import json
import threading
from datetime import timedelta
from html import escape
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID

import pytest
import urllib3
from playwright.sync_api import expect
from werkzeug.serving import make_server
from werkzeug.wrappers import Request, Response

from app.core.db.models.user import UserRole
from app.core.utils.time import utc_now
from app.features.crm.services import xero_oauth_service
from app.utils.config_loader import config
from tests.e2e.conftest import assert_clean_page, attach_probe, login_through_ui, server_tls

pytestmark = pytest.mark.e2e

FIRST = {"id": "connection-1", "tenantId": "tenant-1", "tenantName": "Harbour Gin", "tenantType": "ORGANISATION"}
SECOND = {"id": "connection-2", "tenantId": "tenant-2", "tenantName": "Harbour Rum", "tenantType": "ORGANISATION"}
TOKEN_URL = "https://identity.xero.com/connect/token"
CONNECTIONS_URL = "https://api.xero.com/connections"


class XeroStandIn:
    def __init__(self):
        self.organisations = [FIRST]
        self.codes: set[str] = set()  # given out by the sign-in page, each good for one exchange
        self.access_tokens: list[str] = []
        self.refresh_tokens: list[str] = []
        self.refused_refresh = False
        self.calls: list[tuple[str, str]] = []
        self.bearers: list[str] = []
        self.unexpected: list[str] = []
        self.sign_in_url = ""

    # --- Xero's sign-in page, in the browser -------------------------------------------------------

    def sign_in(self, environ, start_response):
        asked = Request(environ).args
        if "redirect_uri" not in asked:  # the browser asking for a favicon
            return Response(status=404)(environ, start_response)
        code = f"code-{len(self.codes) + 1}"
        self.codes.add(code)
        back = asked["redirect_uri"] + "?"
        allow = escape(back + urlencode({"code": code, "state": asked["state"]}))
        deny = escape(back + urlencode({"error": "access_denied", "state": asked["state"]}))
        page = f'<title>Stand-in for Xero</title><a href="{allow}">Allow access</a> <a href="{deny}">Cancel</a>'
        return Response(page, content_type="text/html")(environ, start_response)

    # --- Xero's API, for the server ----------------------------------------------------------------

    def _tokens(self):
        n = len(self.access_tokens) + 1
        self.access_tokens.append(f"access-{n}")
        self.refresh_tokens.append(f"refresh-{n}")
        return {"access_token": f"access-{n}", "refresh_token": f"refresh-{n}", "expires_in": 1800, "scope": "openid"}

    def answer(self, method, url, body, headers) -> tuple[int, object] | None:
        form = {k: v[0] for k, v in parse_qs(body).items()}
        if (method, url) == ("POST", TOKEN_URL):
            if form["grant_type"] == "authorization_code":
                if form["code"] not in self.codes:
                    return 400, {"error": "invalid_grant"}
                self.codes.remove(form["code"])
                return 200, self._tokens()
            if self.refused_refresh or form["refresh_token"] != self.refresh_tokens[-1]:
                return 400, {"error": "invalid_grant"}
            return 200, self._tokens()
        path = urlsplit(url).path
        if method == "GET" and urlsplit(url).netloc == "api.xero.com":
            self.bearers.append({k.lower(): v for k, v in headers.items()}.get("authorization", ""))
            if self.bearers[-1] != f"Bearer {self.access_tokens[-1]}":
                return 401, {"Title": "Unauthorized", "Detail": "TokenExpired"}
            if url == CONNECTIONS_URL:
                return 200, self.organisations
            for name in ("Contacts", "Invoices", "CreditNotes"):
                if path == f"/api.xro/2.0/{name}":
                    return 200, {name: []}
        return None

    def urlopen(self, pool, method, url, body=None, headers=None, **_kwargs):
        full = f"{pool.scheme}://{pool.host}{url}"
        text = body.decode() if isinstance(body, bytes) else (body or "")
        self.calls.append((method, full.split("?", 1)[0]))
        reply = self.answer(method, full, text, dict(headers or {}))
        if reply is None:
            self.unexpected.append(f"{method} {full}")
            raise urllib3.exceptions.ProtocolError(f"the stand-in has no answer for {method} {full}")
        status, payload = reply
        return urllib3.HTTPResponse(
            body=io.BytesIO(json.dumps(payload).encode()),
            headers={"Content-Type": "application/json"},
            status=status,
            preload_content=_kwargs.get("preload_content", True),
        )

    def refreshes(self):
        return len(self.access_tokens) - 1


@pytest.fixture
def xero(app_url, monkeypatch):
    stand_in = XeroStandIn()
    server = make_server("localhost", 0, stand_in.sign_in, threaded=True, ssl_context=server_tls())
    thread = threading.Thread(target=server.serve_forever, daemon=True, name="xero-stand-in")
    thread.start()
    assert urlsplit(xero_oauth_service.XERO_AUTH_URL).netloc == "login.xero.com"
    stand_in.sign_in_url = f"https://localhost:{server.server_port}/identity/connect/authorize"
    monkeypatch.setattr(xero_oauth_service, "XERO_AUTH_URL", stand_in.sign_in_url)
    # Never the real client: locally its id and secret come from the password store.
    monkeypatch.setattr(type(config), "xero_client_id", "stand-in-client")
    monkeypatch.setattr(type(config), "xero_client_secret", "stand-in-secret")
    monkeypatch.setattr(type(config), "xero_redirect_uri", f"{app_url}/crm/xero/callback")
    monkeypatch.setattr(
        urllib3.connectionpool.HTTPConnectionPool,
        "urlopen",
        lambda pool, method, url, *args, **kwargs: stand_in.urlopen(pool, method, url, *args, **kwargs),
    )
    try:
        yield stand_in
    finally:
        server.shutdown()
        thread.join(timeout=5)
    assert stand_in.unexpected == [], "the server asked for something the stand-in doesn't answer"


@pytest.fixture
def admin(browser, app_url, fresh_user):
    user = fresh_user(UserRole.ADMIN)
    context = browser.new_context(base_url=app_url, ignore_https_errors=True)
    page = context.new_page()
    attach_probe(page)
    login_through_ui(page, user["email"], user["password"])
    page.org_id = UUID(user["org_id"])
    try:
        yield page
    finally:
        context.close()


def _to_the_sign_in_page(page, xero):
    page.goto("/core/integrations")
    page.get_by_role("link", name="Connect Xero").click()
    page.wait_for_url(xero.sign_in_url + "?*")
    asked = parse_qs(urlsplit(page.url).query)
    assert asked["client_id"] == ["stand-in-client"] and asked["response_type"] == ["code"]


def _connect(page, xero):
    _to_the_sign_in_page(page, xero)
    page.get_by_role("link", name="Allow access").click()
    page.wait_for_url("**/crm/customers?xero_connected=1")


def _integrations(page, state, organisation=None):
    page.goto("/core/integrations")
    expect(page.locator(".ig-state").first).to_have_text(state)
    if organisation:
        expect(page.get_by_text(organisation, exact=True)).to_be_visible()


def _token(org_id):
    from app.core.db import SessionLocal
    from app.features.crm.models.xero_oauth_token import XeroOAuthToken

    with SessionLocal() as db:
        row = db.query(XeroOAuthToken).filter(XeroOAuthToken.org_id == org_id).one_or_none()
        if row is None:
            return None
        opened = xero_oauth_service.XeroOAuthService.decrypt
        return opened(row.access_token_encrypted), opened(row.refresh_token_encrypted), row.expires_at


def _expire(org_id):
    from app.core.db import SessionLocal
    from app.features.crm.models.xero_oauth_token import XeroOAuthToken

    with SessionLocal() as db:
        changed = (
            db.query(XeroOAuthToken)
            .filter(XeroOAuthToken.org_id == org_id)
            .update({"expires_at": utc_now() - timedelta(minutes=1)})
        )
        db.commit()
    assert changed == 1


def _run_the_sync(org_id):
    from app.features.xero_sync.services.settings import XeroSyncSettings
    from app.features.xero_sync.services.worker import XeroSyncWorker

    return XeroSyncWorker(settings=XeroSyncSettings(enabled=True)).run_pending(org_ids=[org_id])


def test_connecting_the_only_xero_organisation(admin, xero):
    _connect(admin, xero)
    assert xero.calls == [("POST", TOKEN_URL), ("GET", CONNECTIONS_URL)]
    assert _token(admin.org_id)[:2] == ("access-1", "refresh-1")
    _integrations(admin, "Connected", "Harbour Gin")
    assert_clean_page(admin)


def test_choosing_between_two_xero_organisations(admin, xero):
    xero.organisations = [FIRST, SECOND]
    _to_the_sign_in_page(admin, xero)
    admin.get_by_role("link", name="Allow access").click()
    admin.wait_for_url("**/crm/xero/select-tenant")
    assert _token(admin.org_id) is None, "nothing is connected until one is chosen"
    admin.get_by_text("Harbour Rum", exact=True).click()
    admin.get_by_role("button", name="Connect Selected Organisation").click()
    admin.wait_for_url("**/crm/customers?xero_connected=1")
    _integrations(admin, "Connected", "Harbour Rum")
    expect(admin.get_by_text("Harbour Gin", exact=True)).to_have_count(0)


def test_saying_no_at_xero_connects_nothing(admin, xero):
    _to_the_sign_in_page(admin, xero)
    admin.get_by_role("link", name="Cancel").click()
    admin.wait_for_url("**/core/integrations?error=xero_access_denied")
    expect(admin.locator(".ig-state").first).to_have_text("Not connected")
    assert xero.calls == [] and _token(admin.org_id) is None


def test_an_expired_token_is_refreshed_once_by_the_next_sync(admin, xero):
    _connect(admin, xero)
    _expire(admin.org_id)
    assert _run_the_sync(admin.org_id), "connecting queued the first sync"
    assert xero.refreshes() == 1
    access, refresh, expires_at = _token(admin.org_id)
    assert (access, refresh) == ("access-2", "refresh-2") and expires_at > utc_now()
    synced = [url for method, url in xero.calls if "/api.xro/2.0/" in url]
    assert {url.rsplit("/", 1)[1] for url in synced} >= {"Contacts", "Invoices"}
    assert set(xero.bearers[1:]) == {"Bearer access-2"}, "the expired token was sent to Xero"
    _integrations(admin, "Connected", "Harbour Gin")


def test_a_refused_refresh_asks_the_person_to_connect_again(admin, xero):
    _connect(admin, xero)
    _expire(admin.org_id)
    xero.refused_refresh = True
    _run_the_sync(admin.org_id)
    _integrations(admin, "Needs reconnecting")

    xero.refused_refresh = False
    admin.get_by_role("link", name="Connect again").click()
    admin.wait_for_url(xero.sign_in_url + "?*")
    admin.get_by_role("link", name="Allow access").click()
    admin.wait_for_url("**/crm/customers?xero_connected=1")
    _integrations(admin, "Connected", "Harbour Gin")
