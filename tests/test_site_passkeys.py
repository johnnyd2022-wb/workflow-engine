"""Staff and portal credentials exercise real WebAuthn, PostgreSQL and each site's session issuer."""

import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from click.testing import CliRunner

from app.cli import cli
from app.features.contract_manufacturing.models.orders import ContractCustomer
from app.features.contract_manufacturing.models.portal import PortalSession
from app.features.contract_manufacturing.portal_security import COOKIE_NAME
from app.features.contract_manufacturing.services.portal_auth import revoke_access, token_hash
from app.features.passkeys.models.site_credentials import AdminIdentity, AdminPasskey, PortalPasskey
from tests.passkey_authenticator import SoftAuthenticator
from tests.test_admin_site import _app, _browser, _claims, _google_sign_in
from tests.test_contract_portal import (  # noqa: F401
    PASSWORD,
    _accept,
    _client,
    _principal,
    flask_app,
    portal_world,
    world,
)


def options(client, path):
    response = client.post(path + "/options", json={})
    assert response.status_code == 200, response.get_data(as_text=True)[:200]
    return response.get_json()["options"]


def enrol(client, path, device):
    opts = options(client, path)
    assert opts["authenticatorSelection"]["userVerification"] == "required"
    assert opts["authenticatorSelection"]["residentKey"] == "required"
    result = client.post(path, json={"credential": device.create(opts)})
    assert result.status_code == 200, result.get_data(as_text=True)[:200]


def login(client, path, device, **kwargs):
    opts = options(client, path)
    assert opts["userVerification"] == "required"
    assert not opts.get("allowCredentials")
    return client.post(path, json={"credential": device.get(opts, **kwargs)})


@pytest.fixture
def staff_site(db, monkeypatch):
    email = f"tester-{uuid4()}@example.org"
    app = _app(allowed_emails=frozenset({email}))
    client = _browser(app)
    claims = _claims(email)
    assert _google_sign_in(client, claims, monkeypatch).status_code == 302
    device = SoftAuthenticator("https://admin.biz-e.app", "admin.biz-e.app", synced=False)
    try:
        yield app, client, device, claims
    finally:
        db.rollback()
        db.query(AdminPasskey).filter(AdminPasskey.email == email).delete()
        db.query(AdminIdentity).filter(AdminIdentity.email == email).delete()
        db.commit()


def test_admin_registration_login_and_removal(staff_site, db, monkeypatch):
    app, client, device, claims = staff_site
    page = client.get("/passkeys")
    assert b"Add a passkey" in page.data and "script-src 'nonce-" in page.headers["Content-Security-Policy"]
    enrol(client, "/passkeys/register", device)
    key_id = db.query(AdminPasskey).filter(AdminPasskey.subject == claims["sub"]).one().id
    client.post("/sign-out")
    assert client.get("/passkeys/client.js").status_code == 200
    assert b"Sign in with a passkey" in client.get("/sign-in").data
    assert login(client, "/passkeys/login", device).status_code == 200
    with client.session_transaction() as state:
        assert state["admin_email"] == claims["email"] and state["admin_sub"] == claims["sub"]
        assert state["sid"] and "user_id" not in state
    assert client.get("/organisations").status_code == 200
    assert client.post("/passkeys/register/options").status_code == 403
    assert client.post(f"/passkeys/remove/{key_id}").status_code == 403
    client.post("/sign-out")
    assert _google_sign_in(client, claims, monkeypatch).status_code == 302
    other = _browser(app)
    assert login(other, "/passkeys/login", device).status_code == 200
    assert other.get("/organisations").status_code == 200
    previous_cookie = _browser(app)
    cookie_name = app.config["SESSION_COOKIE_NAME"]
    previous_cookie.set_cookie(cookie_name, client.get_cookie(cookie_name).value)
    assert client.post(f"/passkeys/remove/{key_id}").status_code == 200
    assert other.get("/organisations").status_code == 302
    assert previous_cookie.get("/organisations").status_code == 302
    assert client.get("/organisations").status_code == 200
    client.post("/sign-out")
    assert login(client, "/passkeys/login", device).status_code == 401


def test_admin_requires_allowed_subject_correct_origin_and_uv(staff_site, monkeypatch):
    app, client, device, claims = staff_site
    enrol(client, "/passkeys/register", device)
    client.post("/sign-out")
    device.user_verified = False
    assert login(client, "/passkeys/login", device).status_code == 401
    device.user_verified = True
    assert login(client, "/passkeys/login", device, origin="https://biz-e.app").status_code == 401
    assert login(client, "/passkeys/login", device, user_handle=uuid4().bytes).status_code == 401
    settings = app.extensions["admin_settings"]
    app.extensions["admin_settings"] = replace(settings, allowed_emails=frozenset({"elsewhere@example.org"}))
    assert login(client, "/passkeys/login", device).status_code == 401
    assert client.get("/organisations").status_code == 302
    app.extensions["admin_settings"] = settings
    former = _browser(app)
    assert login(former, "/passkeys/login", device).status_code == 200
    assert _google_sign_in(client, _claims(claims["email"]), monkeypatch).status_code == 302
    assert former.get("/organisations").status_code == 302
    assert client.get("/organisations").status_code == 200
    client.post("/sign-out")
    assert login(client, "/passkeys/login", device).status_code == 401


def test_admin_offboarding_revokes_credentials_and_google_sessions(staff_site, monkeypatch):
    app, client, device, claims = staff_site
    enrol(client, "/passkeys/register", device)
    passkey_browser = _browser(app)
    assert login(passkey_browser, "/passkeys/login", device).status_code == 200

    result = CliRunner().invoke(cli, ["revoke-admin-credentials", "--email", claims["email"].upper()])
    assert result.exit_code == 0, result.output
    assert "Removed 1 passkey(s)" in result.output

    # A fresh Google sign-in after an address is restored must not revive old cookies or keys.
    restored = _browser(app)
    assert _google_sign_in(restored, claims, monkeypatch).status_code == 302
    assert restored.get("/organisations").status_code == 200
    assert client.get("/organisations").status_code == 302
    assert passkey_browser.get("/organisations").status_code == 302
    assert login(passkey_browser, "/passkeys/login", device).status_code == 401


def test_admin_replay_and_stale_google(staff_site):
    app, client, device, _ = staff_site
    enrol(client, "/passkeys/register", device)
    with client.session_transaction() as state:
        state["signed_in_at"] = time.time() - 601
    assert client.post("/passkeys/register/options").status_code == 403
    client.post("/sign-out")
    opts = options(client, "/passkeys/login")
    stale = _browser(app)
    cookie = app.config["SESSION_COOKIE_NAME"]
    stale.set_cookie(cookie, client.get_cookie(cookie).value)
    body = {"credential": device.get(opts)}
    assert client.post("/passkeys/login", json=body).status_code == 200
    assert stale.post("/passkeys/login", json={"credential": device.get(opts)}).status_code == 401
    assert login(client, "/passkeys/login", device, sign_count=1).status_code == 401


def test_admin_csrf():
    client = _browser(_app(csrf=True))
    for path in ("login", "login/options", "register", "register/options"):
        assert client.post("/passkeys/" + path, json={}).status_code == 400


PORTAL = "/portal/api/passkeys"


@pytest.fixture
def portal_keys(portal_world, monkeypatch):  # noqa: F811
    context = portal_world
    for key, value in {
        "PASSKEYS_ENABLED": True,
        "PASSKEY_RP_ID": "test.biz-e.app",
        "PASSKEY_ORIGINS": ("https://test.biz-e.app",),
    }.items():
        monkeypatch.setitem(context["app"].config, key, value)
    client = _accept(context)
    device = SoftAuthenticator("https://test.biz-e.app", "test.biz-e.app")
    enrol(client, PORTAL + "/register", device)
    return context, client, device, f"{PORTAL}/{context['customers'][0]['id']}/login"


def test_portal_login_is_isolated_and_password_remains_available(portal_keys, db):
    context, client, device, path = portal_keys
    p = _principal(db, context)
    key_id = db.query(PortalPasskey).filter_by(org_id=p.org_id, principal_id=p.id).one().id
    assert b"Remove passkey" in client.get("/portal").data
    client.post("/portal/api/logout")
    assert b"Sign in with a passkey" in client.get("/portal/login").data
    assert login(client, path, device).status_code == 200
    cookie = client.get_cookie(COOKIE_NAME)
    assert (
        db.query(PortalSession).filter_by(org_id=p.org_id, token_hash=token_hash(cookie.value)).one().principal_id
        == p.id
    )
    with client.session_transaction() as state:
        assert not set(state) & {"user_id", "org_id", "admin_email", "pending_2fa_user_id"}
    assert client.get("/portal/api/orders").status_code == 200
    assert client.post(PORTAL + "/register/options", json={}).status_code == 403
    client.post("/portal/api/logout")
    body = {"customer_id": str(p.customer_id), "email": p.email, "password": PASSWORD}
    assert client.post("/portal/api/login", json=body).status_code == 200
    other = _client(context)
    assert login(other, path, device).status_code == 200
    assert other.get("/portal/api/orders").status_code == 200
    assert client.post(f"{PORTAL}/remove/{key_id}", json={}).status_code == 200
    assert other.get("/portal/api/orders").status_code == 401
    assert client.get("/portal/api/orders").status_code == 200
    client.post("/portal/api/logout")
    assert login(client, path, device).status_code == 401


def test_portal_customer_boundary_and_revocation(portal_keys, db):
    context, client, device, path = portal_keys
    p = _principal(db, context)
    key = db.query(PortalPasskey).filter_by(org_id=p.org_id, principal_id=p.id).one()
    for index in (1, 2):
        other = _accept(context, index)
        other_p = _principal(db, context, index)
        other_p.email = p.email
        db.commit()
        assert other.post(f"{PORTAL}/remove/{key.id}").status_code == 404
        assert login(_client(context), f"{PORTAL}/{other_p.customer_id}/login", device).status_code == 401
    outsider = _client(context)
    assert login(outsider, path, device, user_handle=uuid4().bytes).status_code == 401
    assert login(outsider, path, device, origin="https://elsewhere.example.org").status_code == 401
    revoke_access(db, p.org_id, p.customer_id, p.id)
    db.commit()
    assert login(outsider, path, device).status_code == 401
    assert client.get("/portal/api/orders").status_code == 401
    assert db.query(PortalPasskey).filter_by(org_id=p.org_id, principal_id=p.id).count() == 0


def test_portal_login_challenge_is_bound_to_customer_link(portal_keys):
    context, _, device, path = portal_keys
    client = _client(context)
    other_path = f"{PORTAL}/{context['customers'][1]['id']}/login"
    opts = options(client, other_path)
    assert client.post(path, json={"credential": device.get(opts)}).status_code == 401
    assert client.get("/portal/api/orders").status_code == 401
    assert login(client, path, device).status_code == 200


def test_portal_registration_challenge_is_bound_to_password_session(portal_keys, db):
    context, client, _, _ = portal_keys
    principal = _principal(db, context)
    path = PORTAL + "/register"
    opts = options(client, path)
    with client.session_transaction() as state:
        pending = state["contract_portal_register"]
    other = _client(context)
    credentials = {"customer_id": str(principal.customer_id), "email": principal.email, "password": PASSWORD}
    assert other.post("/portal/api/login", json=credentials).status_code == 200
    with other.session_transaction() as state:
        state["contract_portal_register"] = pending
    new_device = SoftAuthenticator("https://test.biz-e.app", "test.biz-e.app")
    assert other.post(path, json={"credential": new_device.create(opts)}).status_code == 401
    enrol(other, path, new_device)


def test_portal_inactive_locked_replay_and_uv(portal_keys, db):
    context, _, device, path = portal_keys
    client = _client(context)
    p = _principal(db, context)
    customer = db.query(ContractCustomer).filter_by(id=p.customer_id, org_id=p.org_id).one()
    for row in (p, customer):
        row.is_active = False
        db.commit()
        assert login(client, path, device).status_code == 401
        row.is_active = True
        db.commit()
    p.locked_until = datetime.now(UTC) + timedelta(minutes=5)
    db.commit()
    assert login(client, path, device).status_code == 401
    p.locked_until = None
    db.commit()
    opts = options(client, path)
    device.user_verified = False
    assert client.post(path, json={"credential": device.get(opts)}).status_code == 401
    device.user_verified = True
    assert client.post(path, json={"credential": device.get(opts)}).status_code == 401
    assert client.get_cookie(COOKIE_NAME) is None
    assert login(client, path, device).status_code == 200
