# ruff: noqa: F811  (`world` is a pytest fixture imported from test_passkeys; tests take it as a parameter)
"""Passwordless, username-less passkey sign-in (spec .agents/specs/passkeys.md, "Passwordless sign-in", PL1-PL16).

The software authenticator (tests/passkey_authenticator.py) answers an empty ``allowCredentials`` the way a browser
does with a discoverable passkey: its credential, signed, with the user handle it was registered with. The real
py_webauthn verifies it. Tests are named after the spec's acceptance criteria.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from flask import Response

from app.core.db.models.organisation import Organisation, OrganisationStatus
from app.core.db.models.user import User
from app.core.security.tenant_scope import unscoped
from app.features.account_closure.models import OrgClosure
from app.features.passkeys.models.login_challenge import WebAuthnLoginChallenge
from tests.passkey_authenticator import SoftAuthenticator, b64url, unb64url
from tests.test_passkeys import (
    ORIGIN,
    RP_ID,
    audit,
    enrol,
    login,
    passkey_options,
    passkeys_of,
    pending,
    user_row,
    world,  # noqa: F401  (the shared two-org fixture)
)

GENERIC = "That passkey didn't work. Try again, or sign in with your email and password."


def options(c):
    resp = c.post("/auth/passkey/passwordless/options", json={})
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()["options"]


def verify(c, credential):
    return c.post("/auth/passkey/passwordless/verify", json={"credential": credential})


def signed_in_as(c) -> str | None:
    with c.session_transaction() as sess:
        return sess.get("user_id")


def set_user(db, world, key, **values):
    with unscoped():
        db.query(User).filter(User.id == world["users"][key]["id"]).update(values)
    db.commit()


def with_discoverable_passkey(world, key, **auth_kwargs):
    auth = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID, **auth_kwargs)
    enrol(world, key, auth)
    return auth


@pytest.fixture
def no_rate_limit():
    """Lockout tests send more than the per-IP limit allows; the limit itself is pinned by the PL10 tests."""
    from app.api.routes.auth_routes import limiter

    was = limiter.enabled
    limiter.enabled = False
    yield
    limiter.enabled = was


def landing(world) -> tuple:
    """The sign-in page, which lives on app.app outside the factory (as tests/test_legal_pages.py mounts it)."""
    from app.app import index

    if "index" not in world["app"].view_functions:
        world["app"].add_url_rule("/", "index", index)
    c = world["client"]()
    return c, c.get("/").get_data(as_text=True)


def assert_rejected(resp, c):
    assert resp.status_code == 401, resp.get_json()
    assert signed_in_as(c) is None


# --- PL1 options -------------------------------------------------------------------------------------------


def test_pl1_options_ask_any_discoverable_passkey_with_user_verification_required(world, db):
    c = world["client"]()
    opts = options(c)
    assert opts["allowCredentials"] == []
    assert opts["userVerification"] == "required"
    assert opts["rpId"] == RP_ID
    with c.session_transaction() as sess:
        challenge_id = sess["passkey_passwordless_challenge"]
    db.expire_all()
    row = db.get(WebAuthnLoginChallenge, challenge_id)
    assert row.challenge == unb64url(opts["challenge"])
    assert row.consumed_at is None
    assert timedelta(seconds=115) <= row.expires_at - row.created_at <= timedelta(seconds=125)


def test_pl1_passwordless_routes_answer_404_when_passkeys_are_off(world):
    world["app"].config["PASSKEYS_ENABLED"] = False
    try:
        c = world["client"]()
        assert c.post("/auth/passkey/passwordless/options", json={}).status_code == 404
        assert c.post("/auth/passkey/passwordless/verify", json={}).status_code == 404
    finally:
        world["app"].config["PASSKEYS_ENABLED"] = True


# --- PL2 sign in -------------------------------------------------------------------------------------------


def test_pl2_a_discoverable_passkey_signs_in_with_no_email_or_password(world, db, monkeypatch):
    from app.core.utils import emit_event as emit_module

    emitted = []
    real_emit = emit_module.emit_event
    monkeypatch.setattr(emit_module, "emit_event", lambda **kw: (emitted.append(kw), real_emit(**kw))[1])
    auth = with_discoverable_passkey(world, "alice")
    set_user(db, world, "alice", failed_login_attempts=3)
    [before] = passkeys_of(db, world, "alice")
    with unscoped():
        before.backed_up = False
    db.commit()
    emitted.clear()  # enrolling signed in with a password
    c = world["client"]()
    resp = verify(c, auth.get(options(c)))
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["user"]["id"] == str(world["users"]["alice"]["id"])
    with c.session_transaction() as sess:
        assert sess["user_id"] == str(world["users"]["alice"]["id"])
        assert sess["org_id"] == str(world["orgs"]["a"])
        assert sess.get("auth_stamp")
        assert "passkey_passwordless_challenge" not in sess
    assert c.get("/api/core/passkeys").status_code == 200

    [passkey] = passkeys_of(db, world, "alice")
    assert passkey.last_used_at is not None
    assert passkey.discoverable is True
    assert passkey.backed_up is True  # a synced passkey reports itself backed up
    assert user_row(db, world, "alice").failed_login_attempts == 0
    [login_event] = [e for e in emitted if e["event_type"] == "user.login"]
    assert login_event["entity_id"] == world["users"]["alice"]["id"]
    assert login_event["payload"]["passwordless"] is True
    [used] = audit(db, world, "alice", "passkey_used")
    assert used.meta_data["passwordless"] is True and used.meta_data["user_verified"] is True
    [success] = audit(db, world, "alice", "2fa_success")
    assert success.meta_data["method"] == "passkey" and success.meta_data["passwordless"] is True
    assert audit(db, world, "alice", "login")


def test_pl2_the_session_is_rotated(world):
    auth = with_discoverable_passkey(world, "alice")
    c = world["client"]()
    opts = options(c)
    with c.session_transaction() as sess:
        sess["leftover"] = "from before sign-in"
    assert verify(c, auth.get(opts)).status_code == 200
    with c.session_transaction() as sess:
        assert "leftover" not in sess


def test_pl2_sign_in_hands_back_a_pending_oauth_request(world):
    auth = with_discoverable_passkey(world, "alice")
    c = world["client"]()
    with c.session_transaction() as sess:
        sess["mcp_pending_authorization"] = {"at": time.time(), "params": [["client_id", "abc"], ["state", "s"]]}
    resp = verify(c, auth.get(options(c)))
    assert resp.status_code == 200
    assert resp.get_json()["next"].startswith("/oauth/authorize?")


def test_pl2_a_password_waiting_for_its_second_factor_is_revoked(world, db):
    from app.features.passkeys.models.pending_login import PendingTwoFactorLogin

    auth = with_discoverable_passkey(world, "alice")
    c, _ = pending(world, "alice")
    with c.session_transaction() as sess:
        login_id = sess["pending_2fa_id"]
    assert verify(c, auth.get(options(c))).status_code == 200
    db.expire_all()
    with unscoped():
        assert db.get(PendingTwoFactorLogin, login_id) is None
    with c.session_transaction() as sess:
        assert "pending_2fa_user_id" not in sess


# --- PL3 single use ----------------------------------------------------------------------------------------


def test_pl3_a_replayed_assertion_is_rejected(world):
    auth = with_discoverable_passkey(world, "alice")
    c = world["client"]()
    opts = options(c)
    assertion = auth.get(opts)
    with c.session_transaction() as sess:
        saved = dict(sess)
    assert verify(c, assertion).status_code == 200
    replay_client = world["client"]()
    with replay_client.session_transaction() as sess:
        sess.update(saved)
    assert_rejected(verify(replay_client, assertion), replay_client)


def test_pl3_an_expired_challenge_is_rejected(world, db):
    auth = with_discoverable_passkey(world, "alice")
    c = world["client"]()
    opts = options(c)
    with c.session_transaction() as sess:
        challenge_id = sess["passkey_passwordless_challenge"]
    db.query(WebAuthnLoginChallenge).filter(WebAuthnLoginChallenge.id == challenge_id).update(
        {"expires_at": datetime.now(UTC) - timedelta(seconds=1)}
    )
    db.commit()
    resp = verify(c, auth.get(opts))
    assert_rejected(resp, c)
    assert resp.get_json()["code"] == "challenge_invalid"


def test_pl3_verify_without_asking_for_options_is_rejected(world):
    auth = with_discoverable_passkey(world, "alice")
    c = world["client"]()
    forged = auth.get({"allowCredentials": [], "challenge": b64url(b"x" * 32), "rpId": RP_ID})
    resp = verify(c, forged)
    assert_rejected(resp, c)
    assert resp.get_json()["code"] == "challenge_invalid"


def test_pl3_a_rejected_assertion_still_uses_up_its_challenge(world, db):
    auth = with_discoverable_passkey(world, "alice")
    c = world["client"]()
    opts = options(c)
    with c.session_transaction() as sess:
        saved = dict(sess)
        challenge_id = sess["passkey_passwordless_challenge"]
    assert_rejected(verify(c, auth.get(opts, origin="https://evil.example")), c)
    db.expire_all()
    assert db.get(WebAuthnLoginChallenge, challenge_id).consumed_at is not None
    with c.session_transaction() as sess:
        sess.update(saved)
    assert_rejected(verify(c, auth.get(opts)), c)


def test_pl3_a_second_factor_challenge_is_not_accepted_for_passwordless_sign_in(world):
    """Review !810: a challenge is bound to its ceremony. A second-step challenge (issued only after the
    password) put where the passwordless one goes must not sign anyone in."""
    auth = with_discoverable_passkey(world, "alice")
    c, _ = pending(world, "alice")
    opts = passkey_options(c)
    with c.session_transaction() as sess:
        sess["passkey_passwordless_challenge"] = sess["passkey_login_challenge"]
    credential = auth.credentials[0]
    resp = verify(c, auth.get(opts, credential=credential, user_handle=credential.user_handle))
    assert resp.status_code == 401, resp.get_json()
    assert resp.get_json()["code"] == "challenge_invalid"
    with c.session_transaction() as sess:
        assert "user_id" not in sess


def test_pl3_a_passwordless_challenge_is_not_accepted_as_a_second_factor(world):
    """Review !810, the other direction: a passwordless challenge must not finish a password sign-in."""
    auth = with_discoverable_passkey(world, "alice")
    c, _ = pending(world, "alice")
    opts = options(c)
    with c.session_transaction() as sess:
        sess["passkey_login_challenge"] = sess["passkey_passwordless_challenge"]
    resp = c.post("/auth/passkey/verify", json={"credential": auth.get(opts, credential=auth.credentials[0])})
    assert resp.status_code == 401, resp.get_json()
    with c.session_transaction() as sess:
        assert "user_id" not in sess


def test_pl3_an_assertion_for_another_rp_id_is_rejected(world, db):
    auth = with_discoverable_passkey(world, "alice")
    c = world["client"]()
    assert_rejected(verify(c, auth.get(options(c), rp_id="evil.example")), c)


# --- PL4 user verification ---------------------------------------------------------------------------------


def test_pl4_an_assertion_without_user_verification_is_rejected(world, db):
    auth = with_discoverable_passkey(world, "alice")
    auth.user_verified = False  # touched the key, no PIN or biometric
    c = world["client"]()
    resp = verify(c, auth.get(options(c)))
    assert_rejected(resp, c)
    assert resp.get_json()["error"] == GENERIC
    assert passkeys_of(db, world, "alice")[0].last_used_at is None


def test_pl4_the_same_passkey_without_verification_still_works_as_a_second_factor(world):
    auth = with_discoverable_passkey(world, "alice")
    auth.user_verified = False
    c, _ = pending(world, "alice")
    assert c.post("/auth/passkey/verify", json={"credential": auth.get(passkey_options(c))}).status_code == 200


# --- PL5 handle and credential -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "handle",
    [None, b"", b"short", b"x" * 17],
    ids=["missing", "empty", "too-short", "too-long"],
)
def test_pl5_a_missing_or_malformed_user_handle_is_rejected(world, handle):
    auth = with_discoverable_passkey(world, "alice")
    c = world["client"]()
    resp = verify(c, auth.get(options(c), user_handle=handle))
    assert_rejected(resp, c)
    assert resp.get_json()["error"] == GENERIC


def test_pl5_a_handle_naming_no_user_is_rejected(world):
    auth = with_discoverable_passkey(world, "alice")
    c = world["client"]()
    assert_rejected(verify(c, auth.get(options(c), user_handle=uuid4().bytes)), c)


def test_pl5_an_unregistered_credential_is_rejected(world):
    with_discoverable_passkey(world, "alice")
    stranger = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID)
    stranger.create({"rp": {"id": RP_ID}, "challenge": b64url(b"y" * 32), "user": {"id": b64url(uuid4().bytes)}})
    c = world["client"]()
    assert_rejected(verify(c, stranger.get(options(c))), c)


@pytest.mark.parametrize("other", ["admin", "bob"], ids=["same-org", "other-org"])
def test_pl5_a_credential_signed_with_another_users_handle_is_rejected(world, db, other):
    """Alice's passkey, but the handle says it is someone else's: neither account signs in or is counted."""
    auth = with_discoverable_passkey(world, "alice")
    c = world["client"]()
    resp = verify(c, auth.get(options(c), user_handle=world["users"][other]["id"].bytes))
    assert_rejected(resp, c)
    assert resp.get_json()["error"] == GENERIC
    assert user_row(db, world, "alice").failed_login_attempts == 0
    assert user_row(db, world, other).failed_login_attempts == 0


# --- PL6 sign count ----------------------------------------------------------------------------------------


def test_pl6_a_device_bound_key_whose_count_goes_backwards_is_rejected(world, db, monkeypatch):
    from app.features.passkeys.services import passkey_service

    warnings = []
    monkeypatch.setattr(passkey_service.logger, "warning", lambda event, **kw: warnings.append(event), raising=False)
    auth = with_discoverable_passkey(world, "alice", synced=False)
    c = world["client"]()
    assert verify(c, auth.get(options(c))).status_code == 200
    assert passkeys_of(db, world, "alice")[0].sign_count == 1
    c2 = world["client"]()
    assert_rejected(verify(c2, auth.get(options(c2), sign_count=1)), c2)
    assert passkeys_of(db, world, "alice")[0].sign_count == 1
    assert "passkey_sign_count_regression" in warnings
    # A cloned key is a failed sign-in on that account (PL8).
    assert user_row(db, world, "alice").failed_login_attempts == 1


def test_pl6_the_sign_count_is_checked_against_the_stored_count_read_under_the_lock(world, db, monkeypatch):
    """Review !810: the passkey is found before the account row is locked. A sign-in that raced ahead in that
    gap (stored count now 5) must be seen, so a key presenting count 1 is refused, not accepted against a stale
    count read before the lock (which would also write the count backwards)."""
    from app.core.db import SessionLocal
    from app.features.passkeys.models.user_passkey import UserPasskey
    from app.features.passkeys.repositories.passkey_repo import PasskeyRepository

    auth = with_discoverable_passkey(world, "alice", synced=False)
    original = PasskeyRepository.find_by_credential

    def find_then_race(self, credential_id):
        row = original(self, credential_id)
        other = SessionLocal()
        try:
            with unscoped():
                other.query(UserPasskey).filter(UserPasskey.id == row.id).update({"sign_count": 5})
            other.commit()
        finally:
            other.close()
        return row

    monkeypatch.setattr(PasskeyRepository, "find_by_credential", find_then_race)
    c = world["client"]()
    assert_rejected(verify(c, auth.get(options(c))), c)  # the key's first use: count 1
    assert passkeys_of(db, world, "alice")[0].sign_count == 5


# --- PL7 account state -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "state",
    ["inactive", "pending_invite", "access_expired", "locked", "org_suspended", "two_factor_off"],
)
def test_pl7_an_account_that_cannot_sign_in_is_refused(world, db, state):
    auth = with_discoverable_passkey(world, "alice")
    if state == "inactive":
        set_user(db, world, "alice", is_active=False)
    elif state == "pending_invite":
        set_user(
            db,
            world,
            "alice",
            is_active=False,
            invite_token_hash=uuid4().hex + uuid4().hex,
            invite_expires_at=datetime.now(UTC) + timedelta(days=1),
        )
    elif state == "access_expired":
        set_user(db, world, "alice", access_expires_at=datetime.now(UTC) - timedelta(minutes=1))
    elif state == "locked":
        set_user(db, world, "alice", account_locked_until=datetime.now(UTC) + timedelta(minutes=1))
    elif state == "org_suspended":
        with unscoped():
            db.query(Organisation).filter(Organisation.id == world["orgs"]["a"]).update(
                {"status": OrganisationStatus.SUSPENDED}
            )
        db.commit()
    elif state == "two_factor_off":
        set_user(db, world, "alice", two_factor_enabled=False)
    c = world["client"]()
    resp = verify(c, auth.get(options(c)))
    assert_rejected(resp, c)
    assert resp.get_json()["error"] == GENERIC
    # Refusing an account that can't sign in isn't a failed attempt on it (PL7).
    assert user_row(db, world, "alice").failed_login_attempts == 0
    assert audit(db, world, "alice", "login_failure") == []


@pytest.mark.parametrize(("who", "days", "allowed"), [("admin", 30, True), ("admin", -1, False), ("alice", 30, False)])
def test_a_passkey_lets_only_an_admin_into_a_closing_account(world, db, who, days, allowed):
    """ACCOUNT-CLOSE-REOPEN-GAPS: the same rule as the password and Google, until the grace period ends."""
    auth = with_discoverable_passkey(world, who)
    now = datetime.now(UTC)
    org_id = world["orgs"]["a"]
    with unscoped():
        db.query(Organisation).filter(Organisation.id == org_id).update({"status": OrganisationStatus.CLOSING})
        closure = OrgClosure(
            org_id=org_id,
            status="closing",
            closed_by_user_id=world["users"]["admin"]["id"],
            closed_at=now,
            grace_until=now + timedelta(days=days),
        )
        db.add(closure)
        db.commit()
    try:
        c = world["client"]()
        resp = verify(c, auth.get(options(c)))
        if allowed:
            assert resp.status_code == 200, resp.get_json()
            assert c.get("/account/closed").status_code == 200
            assert c.get("/api/core/processes").status_code == 403
        else:
            assert_rejected(resp, c)
            assert resp.get_json()["error"] == GENERIC
    finally:
        db.rollback()
        with unscoped():
            db.query(OrgClosure).filter(OrgClosure.org_id == org_id).delete(synchronize_session=False)
            db.commit()


# --- PL8 lockout -------------------------------------------------------------------------------------------


def _bad_signature(assertion: dict) -> dict:
    sig = bytearray(unb64url(assertion["response"]["signature"]))
    sig[-1] ^= 0x01
    assertion["response"]["signature"] = b64url(bytes(sig))
    return assertion


def test_pl8_failed_assertions_count_as_failed_logins_and_lock_the_account(world, db, no_rate_limit):
    auth = with_discoverable_passkey(world, "alice")
    for attempt in range(1, 6):
        c = world["client"]()
        assert_rejected(verify(c, _bad_signature(auth.get(options(c)))), c)
        assert user_row(db, world, "alice").failed_login_attempts == attempt
    user = user_row(db, world, "alice")
    assert user.account_locked_until is not None and user.account_locked_until > datetime.now(UTC)
    assert audit(db, world, "alice", "account_locked")
    failures = audit(db, world, "alice", "login_failure")
    assert len(failures) == 5 and all(f.meta_data["method"] == "passkey" for f in failures)
    # Locked means locked: the password is refused, and so is a good passkey.
    _, password_login = login(world, "alice")
    assert password_login.status_code == 401
    c = world["client"]()
    assert_rejected(verify(c, auth.get(options(c))), c)


def test_pl8_a_missing_uv_flag_counts_as_a_failed_login(world, db):
    auth = with_discoverable_passkey(world, "alice")
    auth.user_verified = False
    c = world["client"]()
    assert_rejected(verify(c, auth.get(options(c))), c)
    assert user_row(db, world, "alice").failed_login_attempts == 1


def test_pl8_an_answer_to_an_older_challenge_counts_against_nobody(world, db):
    """Security audit passwordless F1: a second tab (or a renewed autofill request) replaced the session's
    challenge; the person's own passkey answering the old one is refused but isn't a failed sign-in."""
    auth = with_discoverable_passkey(world, "alice")
    c = world["client"]()
    first = options(c)
    options(c)  # the other tab: the session now holds a newer challenge
    resp = verify(c, auth.get(first))
    assert_rejected(resp, c)
    assert user_row(db, world, "alice").failed_login_attempts == 0
    assert audit(db, world, "alice", "login_failure") == []


def test_pl8_an_unknown_credential_counts_against_nobody(world, db, no_rate_limit):
    with_discoverable_passkey(world, "alice")
    stranger = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID)
    # A stranger's own key, claiming to be Alice's through her handle.
    stranger.create(
        {
            "rp": {"id": RP_ID},
            "challenge": b64url(b"y" * 32),
            "user": {"id": b64url(world["users"]["alice"]["id"].bytes)},
        }
    )
    for _ in range(6):
        c = world["client"]()
        assert_rejected(verify(c, stranger.get(options(c))), c)
    user = user_row(db, world, "alice")
    assert user.failed_login_attempts == 0 and user.account_locked_until is None


def test_pl8_a_failed_passwordless_attempt_leaves_a_pending_password_sign_in_alone(world, db):
    from app.features.passkeys.models.pending_login import PendingTwoFactorLogin

    auth = with_discoverable_passkey(world, "alice")
    c, _ = pending(world, "alice")
    with c.session_transaction() as sess:
        login_id = sess["pending_2fa_id"]
    assert_rejected(verify(c, auth.get(options(c), origin="https://evil.example")), c)
    db.expire_all()
    with unscoped():
        assert db.get(PendingTwoFactorLogin, login_id) is not None
    # The second factor can still finish the password sign-in.
    assert c.post("/auth/passkey/verify", json={"credential": auth.get(passkey_options(c))}).status_code == 200


# --- PL9 policy --------------------------------------------------------------------------------------------


def test_pl9_a_passwordless_sign_in_satisfies_the_admin_2fa_policy(world):
    c, resp = login(world, "admin")
    assert resp.get_json()["requires_2fa_enrollment"] is True
    opts = c.post("/api/core/passkeys/register/options", json={}).get_json()["options"]
    auth = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID)
    assert c.post("/api/core/passkeys/register", json={"credential": auth.create(opts)}).status_code == 200

    fresh = world["client"]()
    resp = verify(fresh, auth.get(options(fresh)))
    assert resp.status_code == 200
    assert "requires_2fa_enrollment" not in resp.get_json()
    assert fresh.get("/auth/me").get_json()["user"]["two_factor_enrollment_required"] is False
    assert fresh.get("/api/core/processes").status_code == 200


# --- PL10 rate limits and CSRF -----------------------------------------------------------------------------

# The rates are fixed when the routes are imported, and CI's own process relaxes them. So the tests that need the
# real ones are run again by test_pl10_the_strict_limit_tests_pass_at_production_rates, in a process that has them.
_STRICT_LIMIT_TESTS: list[str] = []


def strict_limits(test):
    """Run this test at production's rates everywhere, CI included."""
    _STRICT_LIMIT_TESTS.append(test.__name__)
    return test


def only_at_production_rates(test):
    """Define this test only in a process with the real limits; the relaxed one leaves it to that child process."""
    from app.api.routes import auth_routes

    return None if auth_routes.USE_RELAXED_AUTH_RATE_LIMITS else test


@strict_limits
def test_pl10_passwordless_routes_are_limited_on_the_client():
    from app.api.routes import auth_routes
    from app.features.passkeys.routes import login_routes

    manager = auth_routes.limiter.limit_manager
    for view, rate in (
        (".passwordless_options", login_routes.PASSWORDLESS_OPTIONS_RATE_LIMIT),
        (".passwordless_verify", auth_routes.SECOND_FACTOR_RATE_LIMIT),
    ):
        registered = [name for name in manager._decorated_limits if name.endswith(view)]
        assert len(registered) == 1, registered
        limits = manager.decorated_limits(registered[0])
        assert {limit.key_func for limit in limits} == {login_routes._passwordless_rate_limit_key}
        if view == ".passwordless_verify":
            # Only failures count (security audit F2). The deduction rule is the same object
            # whether or not the limit strings are relaxed.
            for limit in limits:
                assert limit.deduct_when is not None
                assert limit.deduct_when(Response(status=200)) is False
                assert limit.deduct_when(Response(status=401)) is True
                assert limit.deduct_when(Response(status=400)) is True
        else:
            assert all(limit.deduct_when is None for limit in limits)
        if not auth_routes.USE_RELAXED_AUTH_RATE_LIMITS:
            assert {str(limit.limit) for limit in limits} == {str(r) for r in _parse(rate)}
    assert login_routes.PASSWORDLESS_OPTIONS_RATE_LIMIT == "30 per minute"
    assert auth_routes.SECOND_FACTOR_RATE_LIMIT == "5 per minute;20 per hour"


@only_at_production_rates
@strict_limits
def test_pl10_the_sixth_verify_in_a_minute_from_one_client_is_refused(world):
    from app.api.routes.auth_routes import limiter

    limiter.reset()
    c = world["client"]()
    statuses = [c.post("/auth/passkey/passwordless/verify", json={}).status_code for _ in range(6)]
    assert statuses[:5] == [400] * 5  # an empty body, refused by validation, but counted
    assert statuses[5] == 429
    limiter.reset()


@only_at_production_rates
@strict_limits
def test_pl10_successful_sign_ins_do_not_use_up_the_limit(world):
    """Security audit passwordless F2: one office address, many people signing in, no lock-out."""
    from app.api.routes.auth_routes import limiter

    auth = with_discoverable_passkey(world, "alice")
    limiter.reset()
    for _ in range(7):
        c = world["client"]()
        assert verify(c, auth.get(options(c))).status_code == 200
    limiter.reset()


def _parse(rate):
    from limits import parse_many

    return parse_many(rate)


_RUN_AT_PRODUCTION_RATES = """
import os, sys

import app.utils.config_loader  # reads the caller's settings, so this uses the same database as the suite

caller = {name: os.environ.pop(name, None) for name in ("ENVIRONMENT", "CI", "GITLAB_CI")}
os.environ["ENVIRONMENT"] = "local"

from app.api.routes import auth_routes
from app.features.passkeys.routes import login_routes

assert auth_routes.USE_RELAXED_AUTH_RATE_LIMITS is False
assert login_routes.USE_RELAXED_AUTH_RATE_LIMITS is False

del os.environ["ENVIRONMENT"]
os.environ.update({name: value for name, value in caller.items() if value is not None})

import pytest

sys.exit(pytest.main(["-rA", "-p", "no:cacheprovider", *(arg for arg in sys.argv[1:] if "::" in arg)]))
"""


def test_pl10_the_strict_limit_tests_pass_at_production_rates():
    tests = {f"tests/{Path(__file__).name}::{name}" for name in _STRICT_LIMIT_TESTS}
    assert len(tests) == 3
    # The child only runs the tests. The two route files are named so that the test-impact map, which cannot see
    # inside a child process, selects this test for a merge request that changes them (scripts/tia_probe.py).
    routes = ["app/api/routes/auth_routes.py", "app/features/passkeys/routes/login_routes.py"]
    root = Path(__file__).resolve().parents[1]
    assert all((root / route).is_file() for route in routes)
    result = subprocess.run(
        [sys.executable, "-c", _RUN_AT_PRODUCTION_RATES, *routes, *sorted(tests)],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # A skipped test also exits 0, so name the ones that must have passed.
    assert set(re.findall(r"^PASSED (\S+)", result.stdout, re.M)) == tests, result.stdout


def test_pl10_passwordless_routes_need_a_csrf_token(world):
    world["app"].config["WTF_CSRF_ENABLED"] = True
    try:
        c, page = landing(world)
        for path in ("/auth/passkey/passwordless/options", "/auth/passkey/passwordless/verify"):
            resp = c.post(path, json={})
            assert resp.status_code == 400, (path, resp.status_code)
            assert b"CSRF" in resp.data, (path, resp.data[:200])
        token = re.search(r'id="login-passwordless" data-csrf="([^"]+)"', page).group(1)
        ok = c.post(
            "/auth/passkey/passwordless/options",
            json={},
            headers={"X-CSRFToken": token, "Referer": "https://localhost/"},
        )
        assert ok.status_code == 200
    finally:
        world["app"].config["WTF_CSRF_ENABLED"] = False


def test_pl10_and_pl16_passwordless_routes_are_public_and_blocked_on_the_staff_site():
    from app.api.middleware.tenant_context import PUBLIC_ENDPOINTS
    from app.core.security import access_policy
    from app.core.security.staff_site_endpoint_registry import ENDPOINT_COVERAGE

    for endpoint in ("passkey_login.passwordless_options", "passkey_login.passwordless_verify"):
        assert endpoint in PUBLIC_ENDPOINTS
        assert access_policy.requirement_for(endpoint, "POST") == access_policy.PUBLIC
        assert ENDPOINT_COVERAGE[(endpoint, "POST")] == "blocked"


# --- PL11 registration -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rk", "stored", "label"), [(True, True, "yes"), (False, False, "no"), (None, None, "unknown")]
)
def test_pl11_registration_records_whether_the_browser_says_it_is_discoverable(world, db, rk, stored, label):
    auth = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID, report_rk=rk)
    _, reg, c = enrol(world, "alice", auth)
    assert reg.status_code == 200
    assert reg.get_json()["passkey"]["passwordless"] == label
    assert passkeys_of(db, world, "alice")[0].discoverable is stored
    assert [p["passwordless"] for p in c.get("/api/core/passkeys").get_json()["passkeys"]] == [label]


def test_pl11_registration_options_ask_for_cred_props(world):
    c, _ = login(world, "alice")
    opts = c.post("/api/core/passkeys/register/options", json={}).get_json()["options"]
    assert opts["extensions"]["credProps"] is True
    assert opts["authenticatorSelection"]["residentKey"] == "preferred"


# --- PL12 re-register --------------------------------------------------------------------------------------


def test_pl12_setting_a_passkey_up_again_replaces_it_in_one_go(world, db):
    old_key = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID, synced=False, report_rk=False)
    _, reg, c = enrol(world, "alice", old_key, name="Blue key")
    old_id = reg.get_json()["passkey"]["id"]
    second = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID)
    other = c.post(
        "/api/core/passkeys/register",
        json={
            "credential": second.create(c.post("/api/core/passkeys/register/options", json={}).get_json()["options"])
        },
    )
    assert other.status_code == 200

    resp = c.post("/api/core/passkeys/register/options", json={"replace_passkey_id": old_id})
    assert resp.status_code == 200, resp.get_json()
    opts = resp.get_json()["options"]
    assert opts["authenticatorSelection"]["residentKey"] == "required"
    excluded = {d["id"] for d in opts["excludeCredentials"]}
    assert b64url(old_key.credentials[0].credential_id) not in excluded
    assert b64url(second.credentials[0].credential_id) in excluded

    new_key = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID, synced=False, report_rk=True)
    done = c.post("/api/core/passkeys/register", json={"credential": new_key.create(opts)})
    assert done.status_code == 200, done.get_json()
    assert done.get_json()["backup_codes"] is None
    rows = {str(p.id): p for p in passkeys_of(db, world, "alice")}
    assert old_id not in rows and len(rows) == 2
    replacement = rows[done.get_json()["passkey"]["id"]]
    assert replacement.discoverable is True and replacement.name == "Blue key"
    assert user_row(db, world, "alice").two_factor_enabled is True
    added_ids = {a.meta_data["passkey_id"] for a in audit(db, world, "alice", "passkey_added")}
    assert str(replacement.id) in added_ids
    [removed] = audit(db, world, "alice", "passkey_removed")
    assert removed.meta_data["passkey_id"] == old_id
    assert removed.meta_data["replaced_by"] == str(replacement.id)

    # And the replacement now signs in on its own.
    fresh = world["client"]()
    assert verify(fresh, new_key.get(options(fresh))).status_code == 200


def test_pl12_a_failed_replacement_keeps_the_old_passkey(world, db):
    old_key = SoftAuthenticator(origin=ORIGIN, rp_id=RP_ID, report_rk=False)
    _, reg, c = enrol(world, "alice", old_key)
    old_id = reg.get_json()["passkey"]["id"]
    opts = c.post("/api/core/passkeys/register/options", json={"replace_passkey_id": old_id}).get_json()["options"]
    bad = SoftAuthenticator(origin="https://evil.example", rp_id=RP_ID).create(opts)
    assert c.post("/api/core/passkeys/register", json={"credential": bad}).status_code == 400
    assert [str(p.id) for p in passkeys_of(db, world, "alice")] == [old_id]


def test_pl12_someone_elses_passkey_cannot_be_replaced(world, db):
    _, bob_reg, _ = enrol(world, "bob")
    _, admin_reg, _ = enrol(world, "admin")
    c, _ = login(world, "alice")
    for target in (bob_reg.get_json()["passkey"]["id"], admin_reg.get_json()["passkey"]["id"], str(uuid4()), "nope"):
        resp = c.post("/api/core/passkeys/register/options", json={"replace_passkey_id": target})
        assert resp.status_code == 404, target
        with c.session_transaction() as sess:
            assert "passkey_register_challenge" not in sess
    assert len(passkeys_of(db, world, "bob")) == 1
    assert len(passkeys_of(db, world, "admin")) == 1


# --- PL13 the second-factor path is unchanged --------------------------------------------------------------


def test_pl13_a_passkey_from_before_this_change_still_finishes_a_password_sign_in(world, db):
    auth = with_discoverable_passkey(world, "alice")  # no credProps reported: discoverable is null
    assert passkeys_of(db, world, "alice")[0].discoverable is None
    c, _ = pending(world, "alice")
    opts = passkey_options(c)
    assert opts["allowCredentials"] and opts["userVerification"] == "preferred"
    assert c.post("/auth/passkey/verify", json={"credential": auth.get(opts)}).status_code == 200
    assert passkeys_of(db, world, "alice")[0].discoverable is None  # a second factor proves nothing about it


# --- PL14 / PL15 pages -------------------------------------------------------------------------------------


def test_pl14_the_sign_in_page_offers_a_passkey_and_browser_autofill(world):
    _, page = landing(world)
    assert 'id="login-passwordless-btn"' in page
    assert "Sign in with a passkey" in page
    assert 'autocomplete="username webauthn"' in page


def test_pl14_nothing_about_passkeys_on_the_sign_in_page_when_they_are_off(world):
    world["app"].config["PASSKEYS_ENABLED"] = False
    try:
        _, page = landing(world)
        assert 'id="login-passwordless-btn"' not in page
        assert 'autocomplete="username webauthn"' not in page
        assert 'id="login-email"' in page  # the password form is still there
    finally:
        world["app"].config["PASSKEYS_ENABLED"] = True


def test_pl16_the_login_challenge_table_is_never_exported():
    from app.features.data_export.service import EXCLUDED_TABLES, NON_TENANT_TABLES

    assert "webauthn_login_challenges" in NON_TENANT_TABLES
    assert "webauthn_login_challenges" not in EXCLUDED_TABLES
