"""A passkey signs the member in. The original MCP request still needs consent."""

from urllib.parse import parse_qs, urlparse

import pytest

from app.features.mcp_oauth.models import OAuthAuthorizationCode, OAuthGrant
from app.features.passkeys import config
from tests.mcp_oauth.conftest import PASSWORD
from tests.mcp_oauth.support import authorize_params, authorize_url, pkce_pair
from tests.passkey_authenticator import SoftAuthenticator


@pytest.mark.parametrize("passwordless", [True, False])
def test_mcp_passkey_returns_to_original_consent(world, db, monkeypatch, passwordless):
    rp = config.validate("app.example.test", ["https://app.example.test"])
    settings = {}
    config.apply(settings, rp)
    for key, value in settings.items():
        monkeypatch.setitem(world.app.config, key, value)

    auth = SoftAuthenticator(origin=rp.origins[0], rp_id=rp.rp_id)
    account = world.session("member")
    opts = account.post("/api/core/passkeys/register/options", json={}).get_json()["options"]
    registration = account.post("/api/core/passkeys/register", json={"credential": auth.create(opts)})
    assert registration.status_code == 200

    _, challenge = pkce_pair()
    params = authorize_params(world.client_row.client_id, challenge)
    browser = world.anon()
    hop = browser.get(authorize_url(params))
    assert hop.status_code == 302
    assert hop.location == "/?login=1"
    prefix = "/auth/passkey"
    if passwordless:
        prefix += "/passwordless"
    else:
        credentials = {"email": world.users["member"].email, "password": PASSWORD}
        login = browser.post("/auth/login", json=credentials)
        assert "passkey" in login.get_json()["methods"]

    options = browser.post(f"{prefix}/options", json={}).get_json()["options"]
    verified = browser.post(f"{prefix}/verify", json={"credential": auth.get(options)})
    assert verified.status_code == 200
    target = verified.get_json()["next"]
    assert target.startswith("/oauth/authorize?")
    assert parse_qs(urlparse(target).query) == {k: [v] for k, v in params.items()}
    consent = browser.get(target)
    assert consent.status_code == 200
    assert b'value="approve"' in consent.data
    assert world.client_row.client_name in consent.get_data(as_text=True)
    for model in (OAuthAuthorizationCode, OAuthGrant):
        assert db.query(model).filter_by(org_id=world.org.id).count() == 0

    approval = {**params, "decision": "approve", "access_level": "read"}
    world.enable(enabled=False)
    assert browser.post("/oauth/authorize", data=approval).status_code == 403
    world.enable(roles=["admin"])
    assert browser.post("/oauth/authorize", data=approval).status_code == 403
    world.enable()
    denied = browser.post("/oauth/authorize", data={**approval, "access_level": "write"})
    assert denied.status_code == 302
    assert parse_qs(urlparse(denied.location).query)["error"] == ["invalid_request"]
    for model in (OAuthAuthorizationCode, OAuthGrant):
        assert db.query(model).filter_by(org_id=world.org.id).count() == 0

    approved = browser.post("/oauth/authorize", data=approval)
    assert approved.status_code == 302
    callback = parse_qs(urlparse(approved.location).query)
    assert callback["state"] == [params["state"]]
    assert callback["code"]
    grant = db.query(OAuthGrant).filter_by(org_id=world.org.id).one()
    assert grant.scope == "bize.read"
    assert grant.user_id == world.users["member"].id
    code = db.query(OAuthAuthorizationCode).filter_by(org_id=world.org.id, grant_id=grant.id).one()
    assert code.code_challenge == challenge
