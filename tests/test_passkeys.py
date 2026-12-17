"""Passkeys as a second factor (spec .agents/specs/passkeys.md, plan .agents/plans/passkeys.md).

A software authenticator (tests/passkey_authenticator.py) makes real P-256 registrations and assertions, which the
real py_webauthn verifies. Tests are named after the spec's acceptance criteria.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pyotp
import pytest
from sqlalchemy.exc import IntegrityError

from app.core.db.models.audit_log import AuditLog
from app.core.db.models.organisation import Organisation
from app.core.db.models.trusted_device import TrustedDevice
from app.core.db.models.two_factor_backup_code import TwoFactorBackupCode
from app.core.db.models.user import User, UserRole
from app.core.db.repositories.user_repo import UserRepository
from app.core.security.auth_service import AuthService
from app.core.security.tenant_scope import unscoped
from app.features.passkeys import config as passkey_config
from app.features.passkeys.models.challenge import WebAuthnChallenge
from app.features.passkeys.models.user_passkey import UserPasskey
from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory
from tests.passkey_authenticator import SoftAuthenticator, b64url

PASSWORD = DEFAULT_TEST_PASSWORD
RP_ID = "passkeys.example"
ORIGIN = "https://app.passkeys.example"


# --- fixtures and helpers --------------------------------------------------------------------------------


@pytest.fixture
def world(db):
    """Two orgs: A has a member (alice) and an admin; B has a member (bob). Passkeys on, admin policy on."""
    orgs, users = {}, {}
    repo = UserRepository(db)
    for org_key, people in (
        ("a", (("alice", UserRole.MEMBER), ("admin", UserRole.ADMIN))),
        ("b", (("bob", UserRole.MEMBER),)),
    ):
        org = OrganisationFactory()
        db.commit()
        orgs[org_key] = org.id
        for key, role in people:
            email = f"{key}_{uuid4()}@test.com"
            user = repo.create_user(
                org_id=org.id, email=email, password_hash=AuthService.hash_password(PASSWORD), role=role
            )
            db.commit()
            users[key] = {"email": email, "id": user.id, "org_id": org.id}

    from app.api.app_factory import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    flask_app.config["WTF_CSRF_ENABLED"] = False
    flask_app.config["REQUIRE_ADMIN_2FA"] = True
    passkey_config.apply(flask_app.config, passkey_config.validate(RP_ID, [ORIGIN]))

    def client():
        c = flask_app.test_client()
        c.environ_base["wsgi.url_scheme"] = "https"
        c.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
        return c

    with flask_app.app_context():
        yield {"app": flask_app, "users": users, "orgs": orgs, "client": client}

    db.rollback()
    with unscoped():
        db.query(Organisation).filter(Organisation.id.in_(list(orgs.values()))).delete(synchronize_session=False)
    db.commit()


def login(world, key, client=None):
    c = client or world["client"]()
    resp = c.post("/auth/login", json={"email": world["users"][key]["email"], "password": PASSWORD})
    return c, resp


def enrol(world, key, authenticator=None, *, name=None, credential_id=None):
    """Sign in (password only: no 2FA yet, or a signed-in client), add a passkey, sign out. Returns the
    authenticator and the register response."""
    auth = authenticator or SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID)
    c, resp = login(world, key)
    assert resp.status_code == 200 and "requires_2fa" not in resp.get_json(), resp.get_json()
    opts = c.post("/api/core/passkeys/register/options", json={})
    assert opts.status_code == 200, opts.get_json()
    body = {"credential": auth.create(opts.get_json()["options"], credential_id=credential_id)}
    if name:
        body["name"] = name
    reg = c.post("/api/core/passkeys/register", json=body)
    return auth, reg, c


def pending(world, key):
    """A client whose password is accepted and which now waits on its second factor."""
    c, resp = login(world, key)
    assert resp.get_json().get("requires_2fa") is True, resp.get_json()
    return c, resp.get_json()


def passkey_options(c):
    resp = c.post("/auth/passkey/options", json={})
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["options"]


def user_row(db, world, key) -> User:
    db.expire_all()
    with unscoped():
        return db.query(User).filter(User.id == world["users"][key]["id"]).one()


def passkeys_of(db, world, key) -> list[UserPasskey]:
    db.expire_all()
    with unscoped():
        return db.query(UserPasskey).filter(UserPasskey.user_id == world["users"][key]["id"]).all()


def audit(db, world, key, action) -> list[AuditLog]:
    db.expire_all()
    with unscoped():
        return (
            db.query(AuditLog)
            .filter(AuditLog.user_id == world["users"][key]["id"], AuditLog.action == action)
            .order_by(AuditLog.timestamp)
            .all()
        )


def age_session(c, minutes=30):
    with c.session_transaction() as sess:
        sess["created_at"] = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()


# --- AC1 enrol ---------------------------------------------------------------------------------------------


def test_ac1_first_passkey_turns_2fa_on_and_returns_backup_codes_once(world, db):
    _, reg, _ = enrol(world, "alice")
    assert reg.status_code == 200, reg.get_json()
    body = reg.get_json()
    assert len(body["backup_codes"]) == 10
    assert body["passkey"]["device_label"] == "Synced passkey"
    user = user_row(db, world, "alice")
    assert user.two_factor_enabled is True
    assert user.totp_secret is None
    [passkey] = passkeys_of(db, world, "alice")
    assert passkey.org_id == world["orgs"]["a"]
    assert passkey.backup_eligible and passkey.backed_up
    assert passkey.transports == ["internal", "hybrid"]


def test_ac1_options_carry_configured_rp_preferred_uv_and_exclude_existing(world, db):
    auth, _, c = enrol(world, "alice")
    opts = c.post("/api/core/passkeys/register/options", json={}).get_json()["options"]
    assert opts["rp"] == {"id": RP_ID, "name": "Biz-E"}
    assert opts["authenticatorSelection"]["userVerification"] == "preferred"
    assert opts["attestation"] == "none"
    assert [d["id"] for d in opts["excludeCredentials"]] == [b64url(auth.credentials[0].credential_id)]
    second = c.post("/api/core/passkeys/register", json={"credential": auth.create(opts)})
    assert second.status_code == 200
    assert second.get_json()["backup_codes"] is None


def test_ac1_adding_a_passkey_needs_reauth_once_the_sign_in_is_old(world):
    c, _ = login(world, "alice")
    age_session(c)
    refused = c.post("/api/core/passkeys/register/options", json={})
    assert refused.status_code == 401
    assert refused.get_json()["code"] == "reauth_required"
    wrong = c.post("/api/core/passkeys/register/options", json={"password": "not-the-password"})
    assert wrong.status_code == 401
    ok = c.post("/api/core/passkeys/register/options", json={"password": PASSWORD})
    assert ok.status_code == 200


def test_ac1_an_unconfirmed_authenticator_secret_is_dropped_when_a_passkey_comes_first(world, db):
    c, _ = login(world, "alice")
    assert c.post("/auth/2fa/enroll").status_code == 200  # started, never confirmed
    assert user_row(db, world, "alice").totp_secret is not None
    opts = c.post("/api/core/passkeys/register/options", json={}).get_json()["options"]
    auth = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID)
    assert c.post("/api/core/passkeys/register", json={"credential": auth.create(opts)}).status_code == 200
    user = user_row(db, world, "alice")
    assert user.two_factor_enabled and user.totp_secret is None


def test_ac1_register_without_options_is_rejected(world):
    c, _ = login(world, "alice")
    fake = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID).create({"rp": {"id": RP_ID}, "challenge": b64url(b"x" * 32)})
    resp = c.post("/api/core/passkeys/register", json={"credential": fake})
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "challenge_invalid"


# --- AC2 / AC19 sign in ------------------------------------------------------------------------------------


def test_ac2_sign_in_with_a_passkey(world, db):
    auth, _, _ = enrol(world, "alice")
    c, body = pending(world, "alice")
    assert body["methods"] == ["passkey", "code"]
    opts = passkey_options(c)
    assert opts["rpId"] == RP_ID
    assert [d["id"] for d in opts["allowCredentials"]] == [b64url(auth.credentials[0].credential_id)]
    assert opts["userVerification"] == "preferred"

    resp = c.post("/auth/passkey/verify", json={"credential": auth.get(opts)})
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["message"] == "Login successful"
    with c.session_transaction() as sess:
        assert sess["user_id"] == str(world["users"]["alice"]["id"])
        assert "pending_2fa_user_id" not in sess
    assert c.get("/api/core/passkeys").status_code == 200
    [passkey] = passkeys_of(db, world, "alice")
    assert passkey.last_used_at is not None
    [used] = audit(db, world, "alice", "passkey_used")
    assert used.meta_data["user_verified"] is True


def test_ac2_sign_in_hands_back_a_pending_oauth_request(world):
    auth, _, _ = enrol(world, "alice")
    c, _ = pending(world, "alice")
    with c.session_transaction() as sess:
        sess["mcp_pending_authorization"] = {"at": time.time(), "params": [["client_id", "abc"], ["state", "s"]]}
    opts = passkey_options(c)
    resp = c.post("/auth/passkey/verify", json={"credential": auth.get(opts)})
    assert resp.status_code == 200
    assert resp.get_json()["next"].startswith("/oauth/authorize?")


def test_ac19_login_body_is_unchanged_for_someone_without_a_passkey(world, db):
    user = user_row(db, world, "alice")
    user.totp_secret = pyotp.random_base32()
    user.two_factor_enabled = True
    db.commit()
    _, resp = login(world, "alice")
    assert resp.get_json() == {"requires_2fa": True}


def test_ac19_passkey_options_refused_without_passkeys(world, db):
    user = user_row(db, world, "alice")
    user.totp_secret = pyotp.random_base32()
    user.two_factor_enabled = True
    db.commit()
    c, _ = pending(world, "alice")
    resp = c.post("/auth/passkey/options", json={})
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "no_passkeys"


# --- AC3 fallback ------------------------------------------------------------------------------------------


def test_ac3_authenticator_code_still_works_for_someone_with_a_passkey(world, db):
    _, _, c = enrol(world, "alice")
    enrolled = c.post("/auth/2fa/enroll")
    assert enrolled.status_code == 200
    secret = enrolled.get_json()["secret"]
    # The secret waits in the session: on the row it would already count as a working factor.
    assert user_row(db, world, "alice").totp_secret is None
    totp = pyotp.TOTP(secret)
    now = time.time()
    enabled = c.post("/auth/2fa/enable", json={"token1": totp.at(now - 30), "token2": totp.at(now)})
    assert enabled.status_code == 200, enabled.get_json()
    assert enabled.get_json()["backup_codes"] is None  # the passkey's codes are kept
    assert user_row(db, world, "alice").totp_secret == secret

    c2, body = pending(world, "alice")
    assert body["methods"] == ["passkey", "code"]
    resp = c2.post("/auth/verify-2fa", json={"token": totp.now()})
    assert resp.status_code == 200


def test_ac3_backup_code_works_for_a_passkey_only_user(world):
    _, reg, _ = enrol(world, "alice")
    code = reg.get_json()["backup_codes"][0]
    c, _ = pending(world, "alice")
    resp = c.post("/auth/verify-2fa", json={"token": code})
    assert resp.status_code == 200


# --- AC4 challenge -----------------------------------------------------------------------------------------


def test_ac4_a_replayed_assertion_is_rejected(world):
    auth, _, _ = enrol(world, "alice")
    c, _ = pending(world, "alice")
    opts = passkey_options(c)
    assertion = auth.get(opts)
    # Keep the pending session as it was before the (successful) use, then replay against it.
    with c.session_transaction() as sess:
        saved = dict(sess)
    assert c.post("/auth/passkey/verify", json={"credential": assertion}).status_code == 200
    with c.session_transaction() as sess:
        sess.clear()
        sess.update(saved)
    replay = c.post("/auth/passkey/verify", json={"credential": assertion})
    assert replay.status_code == 401
    with c.session_transaction() as sess:
        assert "user_id" not in sess


def test_ac4_an_expired_challenge_is_rejected(world, db):
    auth, _, _ = enrol(world, "alice")
    c, _ = pending(world, "alice")
    opts = passkey_options(c)
    with unscoped():
        db.query(WebAuthnChallenge).filter(WebAuthnChallenge.user_id == world["users"]["alice"]["id"]).update(
            {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}
        )
    db.commit()
    resp = c.post("/auth/passkey/verify", json={"credential": auth.get(opts)})
    assert resp.status_code == 401
    with c.session_transaction() as sess:
        assert "user_id" not in sess


def test_ac4_a_challenge_issued_to_someone_else_is_rejected(world):
    alice_auth, _, _ = enrol(world, "alice")
    enrol(world, "bob")
    alice_client, _ = pending(world, "alice")
    bob_client, _ = pending(world, "bob")
    passkey_options(alice_client)
    bob_opts = passkey_options(bob_client)
    with bob_client.session_transaction() as sess:
        bob_challenge = sess["passkey_login_challenge"]
    with alice_client.session_transaction() as sess:
        sess["passkey_login_challenge"] = bob_challenge
    resp = alice_client.post(
        "/auth/passkey/verify",
        json={"credential": alice_auth.get(bob_opts, credential=alice_auth.credentials[0])},
    )
    assert resp.status_code == 401


def test_ac4_a_colleagues_challenge_is_rejected(world):
    """Same organisation: the challenge must be bound to the person, not just the tenant."""
    alice_auth, _, _ = enrol(world, "alice")
    enrol(world, "admin")
    alice_client, _ = pending(world, "alice")
    admin_client, _ = pending(world, "admin")
    passkey_options(alice_client)
    admin_opts = passkey_options(admin_client)
    with admin_client.session_transaction() as sess:
        admin_challenge = sess["passkey_login_challenge"]
    with alice_client.session_transaction() as sess:
        sess["passkey_login_challenge"] = admin_challenge
    resp = alice_client.post(
        "/auth/passkey/verify",
        json={"credential": alice_auth.get(admin_opts, credential=alice_auth.credentials[0])},
    )
    assert resp.status_code == 401


def test_ac4_a_register_challenge_cannot_finish_a_sign_in(world):
    """A challenge is bound to the ceremony it was issued for, not only to the person."""
    auth, _, signed_in = enrol(world, "alice")
    register_opts = signed_in.post("/api/core/passkeys/register/options", json={}).get_json()["options"]
    with signed_in.session_transaction() as sess:
        register_challenge = sess["passkey_register_challenge"]

    c, _ = pending(world, "alice")
    passkey_options(c)
    with c.session_transaction() as sess:
        sess["passkey_login_challenge"] = register_challenge
    resp = c.post(
        "/auth/passkey/verify",
        json={"credential": auth.get(register_opts, credential=auth.credentials[0], rp_id=RP_ID)},
    )
    assert resp.status_code == 401
    assert resp.get_json()["error"] == "That passkey request has expired. Please try again."  # no such challenge
    with c.session_transaction() as sess:
        assert "user_id" not in sess


def test_ac4_a_sign_in_challenge_cannot_register_a_passkey(world, db):
    _, _, signed_in = enrol(world, "alice")
    c, _ = pending(world, "alice")
    sign_in_opts = passkey_options(c)
    with c.session_transaction() as sess:
        sign_in_challenge = sess["passkey_login_challenge"]

    register_opts = signed_in.post("/api/core/passkeys/register/options", json={}).get_json()["options"]
    with signed_in.session_transaction() as sess:
        sess["passkey_register_challenge"] = sign_in_challenge
    second = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID)
    credential = second.create({**register_opts, "challenge": sign_in_opts["challenge"]})
    resp = signed_in.post("/api/core/passkeys/register", json={"credential": credential})
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "challenge_invalid"
    assert len(passkeys_of(db, world, "alice")) == 1


def test_ac4_verify_without_a_pending_sign_in_is_refused(world):
    auth, _, _ = enrol(world, "alice")
    c = world["client"]()
    fake = auth.get({"challenge": b64url(b"y" * 32), "rpId": RP_ID}, credential=auth.credentials[0])
    resp = c.post("/auth/passkey/verify", json={"credential": fake})
    assert resp.status_code == 401
    assert c.post("/auth/passkey/options", json={}).status_code == 401


# --- AC5 origin / RP ID ------------------------------------------------------------------------------------


def test_ac5_the_wrong_origin_is_rejected_at_sign_in(world):
    auth, _, _ = enrol(world, "alice")
    c, _ = pending(world, "alice")
    opts = passkey_options(c)
    resp = c.post("/auth/passkey/verify", json={"credential": auth.get(opts, origin="https://evil.example")})
    assert resp.status_code == 401


def test_ac5_the_wrong_rp_id_is_rejected_at_sign_in(world):
    auth, _, _ = enrol(world, "alice")
    c, _ = pending(world, "alice")
    opts = passkey_options(c)
    resp = c.post("/auth/passkey/verify", json={"credential": auth.get(opts, rp_id="evil.example")})
    assert resp.status_code == 401


def test_ac5_the_wrong_origin_is_rejected_at_enrolment(world, db):
    c, _ = login(world, "alice")
    opts = c.post("/api/core/passkeys/register/options", json={}).get_json()["options"]
    auth = SoftAuthenticator(origin="https://evil.example", rp_id=RP_ID)
    resp = c.post("/api/core/passkeys/register", json={"credential": auth.create(opts)})
    assert resp.status_code == 400
    assert passkeys_of(db, world, "alice") == []


def test_ac5_the_host_header_never_changes_the_relying_party(world):
    auth, _, _ = enrol(world, "alice")
    c, _ = pending(world, "alice")
    # Present the same session on a forged host, as a misconfigured proxy or an attacker would.
    cookie = c.get_cookie("session")
    c.set_cookie(cookie.key, cookie.value, domain="evil.example")
    resp = c.post("/auth/passkey/options", json={}, headers={"Host": "evil.example"})
    assert resp.status_code == 200, resp.get_json()
    opts = resp.get_json()["options"]
    assert opts["rpId"] == RP_ID
    forged = auth.get(opts, origin="https://evil.example", rp_id="evil.example")
    resp = c.post("/auth/passkey/verify", json={"credential": forged}, headers={"Host": "evil.example"})
    assert resp.status_code == 401


# --- AC6 sign count ----------------------------------------------------------------------------------------


def test_ac6_a_device_bound_key_whose_count_goes_backwards_is_rejected(world, db):
    auth = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID, synced=False)
    enrol(world, "alice", auth)
    c, _ = pending(world, "alice")
    assert c.post("/auth/passkey/verify", json={"credential": auth.get(passkey_options(c))}).status_code == 200
    assert passkeys_of(db, world, "alice")[0].sign_count == 1

    c2, _ = pending(world, "alice")
    cloned = auth.get(passkey_options(c2), sign_count=1)  # same count again: a cloned key
    assert c2.post("/auth/passkey/verify", json={"credential": cloned}).status_code == 401
    assert passkeys_of(db, world, "alice")[0].sign_count == 1


def test_ac6_synced_passkeys_reporting_zero_keep_working(world, db):
    auth, _, _ = enrol(world, "alice")
    for _ in range(2):
        c, _ = pending(world, "alice")
        resp = c.post("/auth/passkey/verify", json={"credential": auth.get(passkey_options(c))})
        assert resp.status_code == 200
    assert passkeys_of(db, world, "alice")[0].sign_count == 0


# --- AC7 uniqueness ----------------------------------------------------------------------------------------


def test_ac7_a_credential_already_on_another_account_cannot_be_added(world, db):
    auth, _, _ = enrol(world, "alice")
    taken = auth.credentials[0].credential_id
    _, reg, _ = enrol(world, "bob", credential_id=taken)  # other org
    assert reg.status_code == 409
    assert reg.get_json()["code"] == "already_registered"
    assert passkeys_of(db, world, "bob") == []


def test_ac7_the_database_refuses_a_duplicate_credential_id(world, db):
    enrol(world, "alice")
    [existing] = passkeys_of(db, world, "alice")
    bob = world["users"]["bob"]
    db.add(
        UserPasskey(
            org_id=bob["org_id"],
            user_id=bob["id"],
            credential_id=existing.credential_id,
            public_key=b"k",
            name="dup",
            device_type="single_device",
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


# --- AC8 someone else's credential -------------------------------------------------------------------------


def test_ac8_another_users_passkey_cannot_finish_your_sign_in(world):
    enrol(world, "alice")
    bob_auth, _, _ = enrol(world, "bob")  # bob is in the other org
    c, _ = pending(world, "alice")
    opts = passkey_options(c)
    resp = c.post("/auth/passkey/verify", json={"credential": bob_auth.get(opts, credential=bob_auth.credentials[0])})
    assert resp.status_code == 401
    with c.session_transaction() as sess:
        assert "user_id" not in sess


def test_ac8_a_colleagues_passkey_cannot_finish_your_sign_in(world):
    """Same organisation, so the tenant filter alone wouldn't stop it: the credential must be the person's own."""
    enrol(world, "alice")
    admin_auth, _, _ = enrol(world, "admin")  # alice's colleague, same org
    c, _ = pending(world, "alice")
    opts = passkey_options(c)
    resp = c.post(
        "/auth/passkey/verify", json={"credential": admin_auth.get(opts, credential=admin_auth.credentials[0])}
    )
    assert resp.status_code == 401
    with c.session_transaction() as sess:
        assert "user_id" not in sess


# --- AC9 limits --------------------------------------------------------------------------------------------


def test_ac9_five_wrong_second_factors_of_either_kind_end_the_pending_sign_in(world, db):
    from app.features.passkeys.models.pending_login import PendingTwoFactorLogin

    auth, _, _ = enrol(world, "alice")
    c, _ = pending(world, "alice")
    with c.session_transaction() as session:
        login_id = session["pending_2fa_id"]
    for failures in range(1, 5):
        opts = passkey_options(c)
        bad = c.post("/auth/passkey/verify", json={"credential": auth.get(opts, origin="https://evil.example")})
        assert bad.status_code == 401
        db.expire_all()
        assert db.get(PendingTwoFactorLogin, login_id).failures == failures
    fifth = c.post("/auth/verify-2fa", json={"token": "000000"})
    assert fifth.get_json()["error"] == "Too many incorrect codes. Please sign in again."
    db.expire_all()
    assert db.get(PendingTwoFactorLogin, login_id) is None
    assert c.post("/auth/passkey/options", json={}).status_code == 401


# Runs in a fresh process: the rates are fixed when the routes are imported, and CI's own process relaxes them.
_STRICT_SECOND_FACTOR_LIMITS = """
import json, os

import app.utils.config_loader  # reads the caller's settings, so this works wherever the suite does

os.environ["ENVIRONMENT"] = "local"
for marker in ("CI", "GITLAB_CI"):
    os.environ.pop(marker, None)

from flask_limiter.util import get_qualified_name

from app.api.routes import auth_routes
from app.features.passkeys.routes import login_routes

manager = auth_routes.limiter.limit_manager
found = {}
for view in (auth_routes.verify_two_factor, login_routes.login_verify, login_routes.login_options):
    limits = list(manager.decorated_limits(get_qualified_name(view)))
    assert all(limit.key_func is auth_routes._pending_2fa_rate_limit_key for limit in limits), view
    found[view.__name__] = sorted(str(limit.limit) for limit in limits)
print(json.dumps({"relaxed": auth_routes.USE_RELAXED_AUTH_RATE_LIMITS, "limits": found}))
"""


def test_ac9_passkey_routes_are_limited_on_the_pending_account():
    """AC9/AC18: the rates production registers, whatever this process's own environment relaxes."""
    result = subprocess.run(
        [sys.executable, "-c", _STRICT_SECOND_FACTOR_LIMITS],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    second_factor = ["20 per 1 hour", "5 per 1 minute"]
    assert json.loads(result.stdout.splitlines()[-1]) == {
        "relaxed": False,
        "limits": {
            "verify_two_factor": second_factor,
            "login_verify": second_factor,
            "login_options": ["10 per 1 minute"],
        },
    }


# --- AC10 CSRF ---------------------------------------------------------------------------------------------


def test_ac10_passkey_writes_need_a_csrf_token(world):
    enrol(world, "bob")  # a passkey to be asked for at sign-in; set up before CSRF goes on
    world["app"].config["WTF_CSRF_ENABLED"] = True
    try:
        c, _ = login(world, "alice")
        # Signed in: each write is refused by CSRF itself (code "csrf"), not by anything after it.
        for method, path in (
            ("post", "/api/core/passkeys/reauth"),
            ("post", "/api/core/passkeys/register/options"),
            ("post", "/api/core/passkeys/register"),
            ("patch", f"/api/core/passkeys/{uuid4()}"),
            ("delete", f"/api/core/passkeys/{uuid4()}"),
        ):
            resp = getattr(c, method)(path, json={})
            assert resp.status_code == 400, (path, resp.status_code)
            assert resp.get_json().get("code") == "csrf", (path, resp.get_json())
        token = c.get("/auth/csrf-token").get_json()["csrf_token"]
        ok = c.post(
            "/api/core/passkeys/register/options",
            json={},
            headers={"X-CSRFToken": token, "Referer": "https://localhost/core/settings"},
        )
        assert ok.status_code == 200

        # Waiting on the second factor (public routes): Flask-WTF's own 400, before the pending sign-in is read.
        pending_client = world["client"]()
        signed_in = pending_client.post(
            "/auth/login",
            json={"email": world["users"]["bob"]["email"], "password": PASSWORD},
            headers={"Referer": "https://localhost/"},
        )
        assert signed_in.get_json().get("requires_2fa") is True, signed_in.get_json()
        for path in ("/auth/passkey/options", "/auth/passkey/verify"):
            resp = pending_client.post(path, json={})
            assert resp.status_code == 400, (path, resp.status_code)
            assert b"CSRF" in resp.data, (path, resp.data[:200])
    finally:
        world["app"].config["WTF_CSRF_ENABLED"] = False


# --- AC11 manage -------------------------------------------------------------------------------------------


def test_ac11_list_rename_and_remove_your_own(world, db):
    auth, _, c = enrol(world, "alice", name="  Work   laptop ")
    listing = c.get("/api/core/passkeys").get_json()
    [item] = listing["passkeys"]
    assert item["name"] == "Work laptop"
    assert set(item) == {"id", "name", "device_type", "device_label", "passwordless", "created_at", "last_used_at"}
    assert b64url(auth.credentials[0].credential_id) not in repr(listing)

    renamed = c.patch(f"/api/core/passkeys/{item['id']}", json={"name": "Phone"})
    assert renamed.status_code == 200 and renamed.get_json()["passkey"]["name"] == "Phone"
    assert c.patch(f"/api/core/passkeys/{item['id']}", json={"name": "   "}).status_code == 400
    assert c.patch(f"/api/core/passkeys/{item['id']}", json={"name": "x" * 65}).status_code == 400

    # a second one, so removing the first isn't the last factor
    opts = c.post("/api/core/passkeys/register/options", json={}).get_json()["options"]
    assert c.post("/api/core/passkeys/register", json={"credential": auth.create(opts)}).status_code == 200
    assert c.delete(f"/api/core/passkeys/{item['id']}").status_code == 200
    assert len(passkeys_of(db, world, "alice")) == 1
    assert user_row(db, world, "alice").two_factor_enabled is True


def test_ac11_someone_elses_passkey_is_not_found(world):
    _, _, alice_client = enrol(world, "alice")
    _, _, admin_client = enrol(world, "admin")  # same org as alice, different person
    _, _, bob_client = enrol(world, "bob")  # other org
    bob_id = bob_client.get("/api/core/passkeys").get_json()["passkeys"][0]["id"]
    admin_id = admin_client.get("/api/core/passkeys").get_json()["passkeys"][0]["id"]
    # alice (same org) can't touch the admin's; the admin (other org) can't touch bob's.
    for client, target in ((alice_client, admin_id), (admin_client, bob_id)):
        for method, kwargs in (("patch", {"json": {"name": "mine now"}}), ("delete", {"json": {"password": PASSWORD}})):
            resp = getattr(client, method)(f"/api/core/passkeys/{target}", **kwargs)
            assert resp.status_code == 404, (method, resp.get_json())
    listing = bob_client.get("/api/core/passkeys").get_json()["passkeys"]
    assert [p["id"] for p in listing] == [bob_id]
    assert admin_client.patch("/api/core/passkeys/not-a-uuid", json={"name": "x"}).status_code == 404


# --- AC12 last factor --------------------------------------------------------------------------------------


def test_ac12_removing_the_last_factor_needs_the_password_and_turns_2fa_off(world, db):
    _, _, c = enrol(world, "alice")
    with unscoped():
        alice = world["users"]["alice"]
        db.add(
            TrustedDevice(
                org_id=alice["org_id"],
                user_id=alice["id"],
                device_token=f"t-{uuid4()}",
                device_fingerprint="f",
                expires_at=TrustedDevice.get_expiration_date(),
            )
        )
        db.commit()
    pid = c.get("/api/core/passkeys").get_json()["passkeys"][0]["id"]
    refused = c.delete(f"/api/core/passkeys/{pid}", json={})
    assert refused.status_code == 401 and refused.get_json()["code"] == "reauth_required"
    assert c.delete(f"/api/core/passkeys/{pid}", json={"password": "wrong"}).status_code == 401
    ok = c.delete(f"/api/core/passkeys/{pid}", json={"password": PASSWORD})
    assert ok.status_code == 200 and ok.get_json()["two_factor_enabled"] is False
    assert user_row(db, world, "alice").two_factor_enabled is False
    with unscoped():
        assert db.query(TwoFactorBackupCode).filter(TwoFactorBackupCode.user_id == alice["id"]).count() == 0
        assert db.query(TrustedDevice).filter(TrustedDevice.user_id == alice["id"]).count() == 0


def test_ac12_an_admin_cannot_remove_their_last_factor(world, db):
    _, _, c = enrol(world, "admin")
    pid = c.get("/api/core/passkeys").get_json()["passkeys"][0]["id"]
    resp = c.delete(f"/api/core/passkeys/{pid}", json={"password": PASSWORD})
    assert resp.status_code == 403 and resp.get_json()["code"] == "two_factor_required"
    assert len(passkeys_of(db, world, "admin")) == 1


def test_ac12_turning_the_authenticator_app_off_keeps_passkeys_and_2fa_on(world, db):
    _, reg, c = enrol(world, "admin")
    secret = c.post("/auth/2fa/enroll").get_json()["secret"]
    totp = pyotp.TOTP(secret)
    now = time.time()
    assert c.post("/auth/2fa/enable", json={"token1": totp.at(now - 30), "token2": totp.at(now)}).status_code == 200
    resp = c.post("/auth/2fa/disable")  # an admin: allowed, the passkey still meets the policy
    assert resp.status_code == 200, resp.get_json()
    user = user_row(db, world, "admin")
    assert user.totp_secret is None and user.two_factor_enabled is True
    with unscoped():
        assert db.query(TwoFactorBackupCode).filter(TwoFactorBackupCode.user_id == user.id).count() == 10
    # A kept backup code still works.
    c2, _ = pending(world, "admin")
    assert c2.post("/auth/verify-2fa", json={"token": reg.get_json()["backup_codes"][1]}).status_code == 200


# --- AC13 admin policy -------------------------------------------------------------------------------------


def test_ac13_a_passkey_satisfies_the_admin_2fa_policy(world):
    c, resp = login(world, "admin")
    assert resp.get_json()["requires_2fa_enrollment"] is True
    assert c.get("/api/core/processes").status_code == 403
    assert c.get("/api/core/passkeys").status_code == 200  # the Settings card can load
    opts = c.post("/api/core/passkeys/register/options", json={}).get_json()["options"]
    auth = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID)
    assert c.post("/api/core/passkeys/register", json={"credential": auth.create(opts)}).status_code == 200
    assert c.get("/auth/me").get_json()["user"]["two_factor_enrollment_required"] is False
    assert c.get("/api/core/processes").status_code == 200


# --- AC14 audit --------------------------------------------------------------------------------------------


def test_ac14_add_rename_remove_use_and_failure_are_audited_without_secrets(world, db):
    auth, _, c = enrol(world, "alice")
    opts = c.post("/api/core/passkeys/register/options", json={}).get_json()["options"]
    c.post("/api/core/passkeys/register", json={"credential": auth.create(opts)})
    pid = c.get("/api/core/passkeys").get_json()["passkeys"][0]["id"]
    c.patch(f"/api/core/passkeys/{pid}", json={"name": "Phone"})
    c.delete(f"/api/core/passkeys/{pid}")
    c2, _ = pending(world, "alice")
    c2.post("/auth/passkey/verify", json={"credential": auth.get(passkey_options(c2), origin="https://evil.example")})
    c3, _ = pending(world, "alice")
    c3.post("/auth/passkey/verify", json={"credential": auth.get(passkey_options(c3))})

    rows = {}
    for action in ("passkey_added", "passkey_renamed", "passkey_removed", "passkey_used", "2fa_failure"):
        rows[action] = audit(db, world, "alice", action)
        assert rows[action], action
    assert rows["2fa_failure"][-1].meta_data == {"method": "passkey"}
    secrets = {b64url(cred.credential_id) for cred in auth.credentials}
    for action_rows in rows.values():
        for row in action_rows:
            text = repr(row.meta_data)
            assert not any(s in text for s in secrets)
            assert "challenge" not in text and "public_key" not in text


# --- AC15 no ids in the UI ----------------------------------------------------------------------------------


def test_ac15_the_settings_page_renders_no_passkey_ids(world):
    from tests.uuid_text import visible_uuids

    _, _, c = enrol(world, "alice")
    page = c.get("/core/settings")
    assert page.status_code == 200
    assert b"passkeys-card" in page.data
    assert visible_uuids(page.get_data(as_text=True)) == []


# --- AC16 config -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rp_id", "origins"),
    [
        ("", ["https://biz-e.app"]),
        ("biz-e.app", []),
        ("127.0.0.1", ["https://127.0.0.1"]),
        ("biz-e.app", ["http://biz-e.app"]),
        ("biz-e.app", ["https://evil.example"]),
        ("biz-e.app", ["https://notbiz-e.app"]),
        ("biz-e.app", ["https://biz-e.app/path"]),
        ("biz-e.app:443", ["https://biz-e.app"]),
    ],
)
def test_ac16_an_invalid_relying_party_is_refused(rp_id, origins):
    with pytest.raises(passkey_config.PasskeyConfigError):
        passkey_config.validate(rp_id, origins)


@pytest.mark.parametrize(
    ("rp_id", "origins", "expected"),
    [
        ("biz-e.app", ["https://biz-e.app"], ("https://biz-e.app",)),
        ("test.biz-e.app", ["https://test.biz-e.app/"], ("https://test.biz-e.app",)),
        ("biz-e.app", ["https://glass.biz-e.app"], ("https://glass.biz-e.app",)),
        (
            "localhost",
            ["https://localhost:8005", " http://localhost:8005"],
            ("https://localhost:8005", "http://localhost:8005"),
        ),
    ],
)
def test_ac16_valid_relying_parties(rp_id, origins, expected):
    assert passkey_config.validate(rp_id, origins).origins == expected


def test_ac16_environment_overrides_the_ini_and_bad_values_switch_passkeys_off(monkeypatch):
    class Ini:
        def __init__(self, values):
            self.values = values

        def get(self, section, key, fallback=None):
            return self.values.get(key, fallback)

    class App:
        config: dict

    app = App()
    app.config = {}
    monkeypatch.setenv("PASSKEY_RP_ID", "glass.biz-e.app")
    monkeypatch.setenv("PASSKEY_ORIGINS", "https://glass.biz-e.app")
    passkey_config.setup_passkeys(app, Ini({"rp_id": "biz-e.app", "origins": "https://biz-e.app"}))
    assert app.config["PASSKEYS_ENABLED"] and app.config["PASSKEY_RP_ID"] == "glass.biz-e.app"

    monkeypatch.setenv("PASSKEY_ORIGINS", "https://evil.example")
    passkey_config.setup_passkeys(app, Ini({}))
    assert app.config["PASSKEYS_ENABLED"] is False


def test_ac16_endpoints_answer_404_when_passkeys_are_off(world):
    world["app"].config["PASSKEYS_ENABLED"] = False
    try:
        c, _ = login(world, "alice")
        assert c.post("/api/core/passkeys/register/options", json={}).status_code == 404
        assert c.post("/auth/passkey/options", json={}).status_code == 404
        assert c.get("/api/core/passkeys").get_json()["passkeys_enabled"] is False
    finally:
        world["app"].config["PASSKEYS_ENABLED"] = True


# --- AC17 staff admin site ---------------------------------------------------------------------------------


def test_ac17_reset_2fa_on_the_admin_site_removes_passkeys(world, db):
    from app.admin_site.operations import reset_two_factor

    enrol(world, "alice")
    alice = world["users"]["alice"]
    reset_two_factor(db, alice["org_id"], alice["id"], actor="staff@test")
    assert passkeys_of(db, world, "alice") == []
    assert user_row(db, world, "alice").two_factor_enabled is False


# --- AC19 Google sign-in -----------------------------------------------------------------------------------


def test_ac19_a_passkey_finishes_a_google_started_sign_in_and_checks_the_link(world, db):
    from app.core.db.models.user_identity import UserIdentity

    auth, _, _ = enrol(world, "alice")
    alice = world["users"]["alice"]
    subject = f"google-{uuid4()}"
    with unscoped():
        db.add(
            UserIdentity(
                org_id=alice["org_id"],
                user_id=alice["id"],
                provider="google",
                subject=subject,
                email_at_link=alice["email"],
            )
        )
        db.commit()

    def google_pending():
        c, _ = pending(world, "alice")
        with c.session_transaction() as sess:
            sess["pending_auth_method"] = "google"
            sess["pending_google_sub"] = subject
        return c

    c = google_pending()
    resp = c.post("/auth/passkey/verify", json={"credential": auth.get(passkey_options(c))})
    assert resp.status_code == 200
    with c.session_transaction() as sess:
        assert sess.get("google_sub") == subject

    c2 = google_pending()
    opts = passkey_options(c2)
    with unscoped():
        db.query(UserIdentity).filter(UserIdentity.subject == subject).delete()
        db.commit()
    assert c2.post("/auth/passkey/verify", json={"credential": auth.get(opts)}).status_code == 401


def test_ac19_the_google_challenge_page_offers_a_passkey_first(world):
    enrol(world, "alice")
    c = world["client"]()
    with c.session_transaction() as sess:
        sess["pending_2fa_user_id"] = str(world["users"]["alice"]["id"])
        sess["pending_2fa_created_at"] = datetime.now(UTC).isoformat()
        sess["pending_auth_method"] = "google"
        sess["pending_google_sub"] = "x"
    page = c.get("/auth/google/challenge").get_data(as_text=True)
    assert "Use your passkey" in page
    assert page.index("Use your passkey") < page.index("Authenticator or backup code")


# --- AC20 remember this device -----------------------------------------------------------------------------


def test_ac20_remember_this_device_after_a_passkey(world, db):
    auth, _, _ = enrol(world, "alice")
    c, _ = pending(world, "alice")
    resp = c.post(
        "/auth/passkey/verify",
        json={
            "credential": auth.get(passkey_options(c)),
            "remember_device": True,
            "device_fingerprint": {"userAgent": "UA", "platform": "Mac"},
        },
    )
    assert resp.status_code == 200
    assert "trusted_device_token=" in resp.headers.get("Set-Cookie", "")


# --- AC21 data export --------------------------------------------------------------------------------------


def test_ac21_passkey_tables_are_not_exported():
    from app.features.data_export.service import EXCLUDED_TABLES

    assert "user_passkeys" in EXCLUDED_TABLES
    assert "webauthn_challenges" in EXCLUDED_TABLES
    assert "pending_two_factor_logins" in EXCLUDED_TABLES


# --- Security audit follow-ups (.agents/reports/passkeys/security-audit.md) -------------------------------


def _session_payload(c) -> str:
    """The session cookie as the browser holds it, decoded: what anyone with a copy of the cookie can read."""
    from flask import current_app

    cookie = c.get_cookie(current_app.config.get("SESSION_COOKIE_NAME", "session"))
    serializer = current_app.session_interface.get_signing_serializer(current_app)
    return json.dumps(serializer.loads(cookie.value), default=str)


def test_audit_f2_the_pending_authenticator_secret_is_not_readable_from_the_cookie(world):
    _, _, c = enrol(world, "alice")
    secret = c.post("/auth/2fa/enroll").get_json()["secret"]
    payload = _session_payload(c)
    assert "pending_totp_secret" in payload  # it is in the session...
    assert secret not in payload  # ...but not in the clear
    # And it still confirms: two codes from that secret turn the authenticator app on.
    totp = pyotp.TOTP(secret)
    now = time.time()
    assert c.post("/auth/2fa/enable", json={"token1": totp.at(now - 30), "token2": totp.at(now)}).status_code == 200


def test_audit_f2_a_pending_authenticator_secret_expires(world, db, monkeypatch):
    from app.api.routes import auth_routes

    _, _, c = enrol(world, "alice")
    secret = c.post("/auth/2fa/enroll").get_json()["secret"]
    monkeypatch.setattr(auth_routes, "PENDING_TOTP_SECRET_MINUTES", 0)
    time.sleep(1.1)
    totp = pyotp.TOTP(secret)
    now = time.time()
    resp = c.post("/auth/2fa/enable", json={"token1": totp.at(now - 30), "token2": totp.at(now)})
    assert resp.status_code == 400
    assert user_row(db, world, "alice").totp_secret is None


def test_audit_f4_adding_an_authenticator_app_to_a_passkey_account_needs_reauth(world):
    _, _, c = enrol(world, "alice")
    age_session(c)
    refused = c.post("/auth/2fa/enroll")
    assert refused.status_code == 401 and refused.get_json()["code"] == "reauth_required"
    assert c.post("/api/core/passkeys/reauth", json={}).status_code == 401
    assert c.post("/api/core/passkeys/reauth", json={"password": "not-the-password"}).status_code == 401
    assert c.post("/auth/2fa/enroll").status_code == 401
    assert c.post("/api/core/passkeys/reauth", json={"password": PASSWORD}).status_code == 200
    assert c.post("/auth/2fa/enroll").status_code == 200


def test_audit_f4_a_fresh_sign_in_counts_as_reauth(world):
    _, _, c = enrol(world, "alice")
    assert c.post("/api/core/passkeys/reauth", json={}).get_json() == {"confirmed": True}
    assert c.post("/auth/2fa/enroll").status_code == 200


def test_audit_f6_password_checks_share_one_tight_bucket():
    from app.api.routes import auth_routes
    from app.features.passkeys.routes import manage_routes, reauth

    assert manage_routes.passkeys_bp  # imported, so its limits are registered
    manager = auth_routes.limiter.limit_manager
    scopes = set()
    for view in ("confirm_identity", "registration_options", "remove_passkey"):
        registered = [name for name in manager._decorated_limits if name.endswith(f"manage_routes.{view}.{view}")]
        assert len(registered) == 1, registered
        limits = list(manager.decorated_limits(registered[0]))
        assert {str(limit.limit) for limit in limits} == {"5 per 1 minute", "20 per 1 hour"}
        assert all(limit.shared for limit in limits)
        scopes |= {limit.scope for limit in limits}
    assert scopes == {reauth.REAUTH_RATE_SCOPE}


def test_audit_f3_removing_a_passkey_waits_for_the_person_row_lock(world, db):
    """A removal locks the person's row before it counts the remaining factors, so a second removal (or turning
    the authenticator app off) racing it sees the first one's result instead of the same stale count."""
    import threading

    from app.core.db import engine

    _, _, c = enrol(world, "alice")
    auth2 = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID)
    opts = c.post("/api/core/passkeys/register/options", json={}).get_json()["options"]
    assert c.post("/api/core/passkeys/register", json={"credential": auth2.create(opts)}).status_code == 200
    first = passkeys_of(db, world, "alice")[0]

    holder = engine.connect()
    tx = holder.begin()
    holder.exec_driver_sql("SELECT 1 FROM users WHERE id = %s FOR UPDATE", (str(world["users"]["alice"]["id"]),))
    result = {}
    worker = threading.Thread(target=lambda: result.setdefault("resp", c.delete(f"/api/core/passkeys/{first.id}")))
    worker.start()
    worker.join(timeout=1.5)
    blocked = worker.is_alive()
    # Blocked before deleting anything: the lock is taken ahead of the factor count, not just by a later write.
    still_there = holder.exec_driver_sql(
        "SELECT count(*) FROM user_passkeys WHERE user_id = %s", (str(world["users"]["alice"]["id"]),)
    ).scalar()
    tx.rollback()
    holder.close()
    worker.join(timeout=15)
    assert blocked, "the removal didn't wait for the row lock"
    assert still_there == 2, "the removal deleted before taking the lock"
    assert result["resp"].status_code == 200


def test_new_sign_in_clears_the_previous_passkey_ceremony(world):
    enrol(world, "alice")
    client, _ = pending(world, "alice")
    passkey_options(client)
    _, response = login(world, "alice", client)
    assert response.get_json()["requires_2fa"]
    with client.session_transaction() as session:
        assert "passkey_login_challenge" not in session


def test_restarting_sign_in_retires_the_previous_pending_login(world, db):
    from app.features.passkeys.models.pending_login import PendingTwoFactorLogin

    enrol(world, "alice")
    client, _ = pending(world, "alice")
    with client.session_transaction() as session:
        old_id = session["pending_2fa_id"]
    login(world, "alice", client)
    with client.session_transaction() as session:
        assert session["pending_2fa_id"] != old_id
    assert db.get(PendingTwoFactorLogin, old_id) is None
    client.post("/auth/2fa/cancel")
    alice = world["users"]["alice"]
    with unscoped():
        assert db.query(PendingTwoFactorLogin).filter_by(org_id=alice["org_id"], user_id=alice["id"]).count() == 0


@pytest.mark.parametrize("endpoint", ["enroll", "enable", "disable"])
def test_totp_management_requires_csrf(world, endpoint):
    client, response = login(world, "alice")
    assert response.status_code == 200
    world["app"].config["WTF_CSRF_ENABLED"] = True
    response = client.post(f"/auth/2fa/{endpoint}", json={})
    assert response.status_code == 400
    assert response.get_json()["code"] == "csrf"


def test_disabling_totp_requires_recent_authentication(world, db):
    _, _, client = enrol(world, "alice")
    user = user_row(db, world, "alice")
    user.totp_secret = pyotp.random_base32()
    db.commit()
    age_session(client)
    response = client.post("/auth/2fa/disable", json={})
    assert response.status_code == 401
    assert response.get_json()["code"] == "reauth_required"
    assert user_row(db, world, "alice").totp_secret
    response = client.post("/auth/2fa/disable", json={"password": PASSWORD})
    assert response.status_code == 200
    user = user_row(db, world, "alice")
    assert user.totp_secret is None and user.two_factor_enabled


def test_failed_registration_retires_the_challenge(world, db):
    client, response = login(world, "alice")
    assert response.status_code == 200
    options = client.post("/api/core/passkeys/register/options", json={}).get_json()["options"]
    with client.session_transaction() as session:
        challenge_id = session["passkey_register_challenge"]
    wrong_origin = SoftAuthenticator(origin="https://other.passkeys.example", rp_id=RP_ID)
    response = client.post("/api/core/passkeys/register", json={"credential": wrong_origin.create(options)})
    assert response.status_code == 400
    assert db.get(WebAuthnChallenge, challenge_id).consumed_at is not None


def test_reloading_totp_setup_keeps_the_original_expiry(world, monkeypatch):
    _, _, client = enrol(world, "alice")
    first = client.post("/auth/2fa/enroll")
    with client.session_transaction() as session:
        pending_secret = session["pending_totp_secret"]
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 2)
    second = client.post("/auth/2fa/enroll")
    assert first.get_json()["secret"] == second.get_json()["secret"]
    with client.session_transaction() as session:
        assert session["pending_totp_secret"] == pending_secret


def test_disabled_passkeys_are_omitted_from_login_methods(world):
    enrol(world, "alice")
    world["app"].config["PASSKEYS_ENABLED"] = False
    _, body = pending(world, "alice")
    assert body == {"requires_2fa": True}


def test_malformed_origin_disables_passkeys(monkeypatch):
    from flask import Flask

    monkeypatch.setenv("PASSKEY_RP_ID", RP_ID)
    monkeypatch.setenv("PASSKEY_ORIGINS", "https://[")
    app = Flask(__name__)
    passkey_config.setup_passkeys(app, type("Ini", (), {"get": lambda self, section, key, default: default})())
    assert app.config["PASSKEYS_ENABLED"] is False


def test_first_totp_setup_rolls_back_if_backup_codes_fail(world, db, monkeypatch):
    client, response = login(world, "alice")
    assert response.status_code == 200
    totp = pyotp.TOTP(client.post("/auth/2fa/enroll").get_json()["secret"])
    now = time.time()

    def fail_to_generate(*args, **kwargs):
        raise RuntimeError("backup codes unavailable")

    monkeypatch.setattr(AuthService, "generate_backup_codes", fail_to_generate)
    response = client.post("/auth/2fa/enable", json={"token1": totp.at(now - 30), "token2": totp.at(now)})
    assert response.status_code == 500
    assert not user_row(db, world, "alice").two_factor_enabled
