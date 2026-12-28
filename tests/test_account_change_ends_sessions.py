"""A credential or access change ends the person's sessions and cuts their Pulse streams
(wb SESSION-END-ON-ACCOUNT-CHANGE).

Sessions are signed cookies with no per-user index, so a change ends them by bumping
``users.session_generation``: ``session_stamp`` covers it and ``tenant_context`` ends a session whose stamp
is from an earlier generation, as it does after a password change (GL-A02). The open Pulse streams get the
same ``pulse_control`` disconnect logout sends (PULSE-LOGOUT-REVOKE).

- The person changed their own credentials: their other sessions end, this one stays.
- An admin (in the app, on the staff admin site, or from the CLI) acted on them: every session ends, and a
  deactivated person's old sessions stay ended if they are brought back.
- A role change keeps sessions (permissions are read on every request) but cuts streams, whose topics
  were granted under the old role.
"""

import json
import select
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pyotp
import pytest

from app.admin_site import operations as ops
from app.core.db.models.audit_log import AuditLog
from app.core.db.models.org_role import OrgRole
from app.core.db.models.organisation import Organisation
from app.core.db.models.trusted_device import TrustedDevice
from app.core.db.models.two_factor_backup_code import TwoFactorBackupCode
from app.core.db.models.user import User, UserRole
from app.core.db.models.user_identity import UserIdentity
from app.core.db.repositories.user_repo import UserRepository
from app.core.security.auth_service import AuthService, auth_stamp, session_stamp
from app.features.passkeys.models.user_passkey import UserPasskey
from tests.factories import OrganisationFactory
from tests.test_custom_roles import seen

PASSWORD = "TestPass123!"
SIGNED_IN_ONLY = "/auth/csrf-token"


@pytest.fixture
def world(db):
    org = OrganisationFactory()
    db.commit()
    org_id = org.id

    from app.api.app_factory import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    flask_app.config["WTF_CSRF_ENABLED"] = False

    yield flask_app, org_id

    db.rollback()
    for model in (AuditLog, TrustedDevice, TwoFactorBackupCode, UserIdentity, UserPasskey):
        db.query(model).filter(model.org_id == org_id).delete(synchronize_session=False)
    db.query(User).filter(User.org_id == org_id).delete(synchronize_session=False)
    db.query(OrgRole).filter(OrgRole.org_id == org_id).delete(synchronize_session=False)
    db.query(Organisation).filter(Organisation.id == org_id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def pulse_control():
    """Every pulse_control NOTIFY that commits while the test runs (a raw LISTEN connection)."""
    from app.core.db import engine

    raw = engine.raw_connection()
    conn = raw.driver_connection
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute("LISTEN pulse_control")

    def drain(timeout: float = 0.5) -> list[dict]:
        deadline = time.monotonic() + timeout
        out = []
        while (remaining := deadline - time.monotonic()) > 0:
            if select.select([conn], [], [], remaining) == ([], [], []):
                break
            conn.poll()
            while conn.notifies:
                note = conn.notifies.pop(0)
                if note.channel == "pulse_control":
                    out.append(json.loads(note.payload))
        return out

    yield drain
    with conn.cursor() as cur:
        cur.execute("UNLISTEN *")
    raw.invalidate()


def _client(flask_app):
    c = flask_app.test_client()
    c.environ_base["wsgi.url_scheme"] = "https"
    c.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    return c


def _person(db, org_id, role=UserRole.MEMBER) -> User:
    user = UserRepository(db).create_user(
        org_id=org_id,
        email=f"user_{uuid4()}@test.com",
        password_hash=AuthService.hash_password(PASSWORD),
        is_active=True,
        role=role,
    )
    db.commit()
    return user


def _signed_in(flask_app, user):
    """A real password sign-in (no 2FA yet), so the session is exactly what login issues."""
    client = _client(flask_app)
    resp = client.post("/auth/login", json={"email": user.email, "password": PASSWORD})
    assert resp.status_code == 200, resp.data
    assert client.get(SIGNED_IN_ONLY).status_code == 200
    return client


def _two_devices(flask_app, user):
    return _signed_in(flask_app, user), _signed_in(flask_app, user)


def _cut(user) -> dict:
    return {"action": "disconnect", "user": str(user.id), "org": str(user.org_id)}


def _turn_on_totp(db, user):
    user = db.get(User, user.id)  # a request in between ends the session the test's copy came from
    user.totp_secret = pyotp.random_base32()
    user.two_factor_enabled = True
    db.commit()


def _add_passkey(db, user) -> UserPasskey:
    passkey = UserPasskey(
        org_id=user.org_id,
        user_id=user.id,
        credential_id=uuid4().bytes,
        public_key=b"test-key",
        name="Laptop",
        device_type="single_device",
    )
    db.add(passkey)
    db.get(User, user.id).two_factor_enabled = True
    db.commit()
    return passkey


def _link_google(db, user):
    db.add(
        UserIdentity(
            org_id=user.org_id, user_id=user.id, provider="google", subject=str(uuid4()), email_at_link=user.email
        )
    )
    db.commit()


# --- the stamp itself ------------------------------------------------------------------------


def test_generation_zero_keeps_the_stamp_every_existing_session_carries(world, db):
    """Deploying this must sign no one out: a session signed in before carries auth_stamp(password)."""
    _, org_id = world
    user = _person(db, org_id)
    assert user.session_generation == 0
    assert session_stamp(user) == auth_stamp(user.password_hash)
    user.session_generation = 1
    assert session_stamp(user) != auth_stamp(user.password_hash)


# --- the person changes their own credentials: other sessions end, this one stays -------------


def test_changing_your_password_cuts_your_streams(world, db, pulse_control):
    flask_app, org_id = world
    user = _person(db, org_id)
    here, there = _two_devices(flask_app, user)
    pulse_control()

    resp = here.post(
        "/auth/change-password",
        json={"current_password": PASSWORD, "new_password": "N3w-Passw0rd!x", "new_password_confirm": "N3w-Passw0rd!x"},
    )

    assert resp.status_code == 200, resp.data
    assert pulse_control() == [_cut(user)]
    assert here.get(SIGNED_IN_ONLY).status_code == 200
    assert there.get(SIGNED_IN_ONLY).status_code == 401


def test_turning_off_2fa_ends_your_other_sessions(world, db, pulse_control):
    flask_app, org_id = world
    user = _person(db, org_id)
    here, there = _two_devices(flask_app, user)
    _turn_on_totp(db, user)
    pulse_control()

    resp = here.post("/auth/2fa/disable", json={"password": PASSWORD})

    assert resp.get_json() == {"disabled": True}, resp.data
    assert pulse_control() == [_cut(user)]
    assert here.get(SIGNED_IN_ONLY).status_code == 200
    assert there.get(SIGNED_IN_ONLY).status_code == 401


def test_removing_the_authenticator_app_while_passkeys_remain_ends_your_other_sessions(world, db, pulse_control):
    flask_app, org_id = world
    user = _person(db, org_id)
    here, there = _two_devices(flask_app, user)
    _turn_on_totp(db, user)
    _add_passkey(db, user)
    pulse_control()

    resp = here.post("/auth/2fa/disable", json={"password": PASSWORD})

    assert resp.get_json() == {"disabled": True, "two_factor_enabled": True}, resp.data
    assert pulse_control() == [_cut(user)]
    assert here.get(SIGNED_IN_ONLY).status_code == 200
    assert there.get(SIGNED_IN_ONLY).status_code == 401


def test_removing_a_passkey_ends_your_other_sessions(world, db, pulse_control):
    flask_app, org_id = world
    user = _person(db, org_id)
    here, there = _two_devices(flask_app, user)
    _turn_on_totp(db, user)  # so this passkey is not the last factor
    passkey = _add_passkey(db, user)
    pulse_control()

    resp = here.delete(f"/api/core/passkeys/{passkey.id}")

    assert resp.status_code == 200, resp.data
    assert pulse_control() == [_cut(user)]
    assert here.get(SIGNED_IN_ONLY).status_code == 200
    assert there.get(SIGNED_IN_ONLY).status_code == 401


def test_unlinking_google_ends_your_other_sessions(world, db, pulse_control):
    flask_app, org_id = world
    user = _person(db, org_id)
    here, there = _two_devices(flask_app, user)
    _link_google(db, user)
    pulse_control()

    resp = here.post("/auth/google/unlink", data={"password": PASSWORD})

    assert resp.status_code == 302 and resp.location.endswith("google=unlinked"), resp.data
    assert pulse_control() == [_cut(user)]
    assert here.get(SIGNED_IN_ONLY).status_code == 200
    assert there.get(SIGNED_IN_ONLY).status_code == 401


def test_adding_a_password_to_a_google_account_cuts_your_streams(world, db, pulse_control):
    flask_app, org_id = world
    user = _person(db, org_id)
    user.password_hash = ""
    db.commit()
    user = db.get(User, user.id)
    _link_google(db, user)
    subject = db.query(UserIdentity.subject).filter(UserIdentity.user_id == user.id).scalar()
    browser = _client(flask_app)
    with browser.session_transaction() as s:
        s.update(AuthService(db).generate_session(user))
        s.update(auth_method="google", google_sub=subject, google_authenticated_at=time.time())
    pulse_control()

    resp = browser.post(
        "/auth/google/password", data={"password": "N3w-Passw0rd!x", "password_confirm": "N3w-Passw0rd!x"}
    )

    assert resp.status_code == 302 and resp.location.endswith("google=password-added"), resp.data
    assert pulse_control() == [_cut(user)]
    assert browser.get(SIGNED_IN_ONLY).status_code == 200


def test_ending_your_own_sessions_cuts_only_yours(world, db, pulse_control):
    """A colleague in the same org keeps their session and their streams."""
    flask_app, org_id = world
    user, colleague = _person(db, org_id), _person(db, org_id)
    here = _signed_in(flask_app, user)
    theirs = _signed_in(flask_app, colleague)
    _turn_on_totp(db, user)
    pulse_control()

    here.post("/auth/2fa/disable", json={"password": PASSWORD})

    assert [c["user"] for c in pulse_control()] == [str(user.id)]
    assert theirs.get(SIGNED_IN_ONLY).status_code == 200


# --- an org admin acts on someone: every session ends ----------------------------------------


def test_deactivating_someone_ends_their_sessions_for_good(world, db, pulse_control):
    """Deactivation already refused their cookie; bringing them back used to let that same cookie in again."""
    flask_app, org_id = world
    admin = _signed_in(flask_app, _person(db, org_id, UserRole.ADMIN))
    user = _person(db, org_id)
    theirs = _signed_in(flask_app, user)
    copy = theirs.get_cookie("session").value
    pulse_control()

    assert admin.patch(f"/org/users/{user.id}", json={"is_active": False}).status_code == 200
    assert pulse_control() == [_cut(user)]
    assert admin.patch(f"/org/users/{user.id}", json={"is_active": True}).status_code == 200

    theirs.set_cookie("session", copy, domain="localhost")
    assert theirs.get(SIGNED_IN_ONLY).status_code == 401


def test_removing_someone_ends_their_sessions_for_good(world, db, pulse_control):
    flask_app, org_id = world
    admin = _signed_in(flask_app, _person(db, org_id, UserRole.ADMIN))
    user = _person(db, org_id)
    theirs = _signed_in(flask_app, user)
    copy = theirs.get_cookie("session").value
    pulse_control()

    assert admin.delete(f"/org/users/{user.id}").status_code == 200
    assert pulse_control() == [_cut(user)]
    assert admin.patch(f"/org/users/{user.id}", json={"is_active": True}).status_code == 200

    theirs.set_cookie("session", copy, domain="localhost")
    assert theirs.get(SIGNED_IN_ONLY).status_code == 401


def test_changing_someones_role_cuts_their_streams_but_keeps_them_signed_in(world, db, pulse_control):
    flask_app, org_id = world
    admin = _signed_in(flask_app, _person(db, org_id, UserRole.ADMIN))
    user = _person(db, org_id, UserRole.ADMIN)
    theirs = _signed_in(flask_app, user)
    pulse_control()

    assert admin.patch(f"/org/users/{user.id}", json={"role": "member"}).status_code == 200

    assert pulse_control() == [_cut(user)]
    assert theirs.get(SIGNED_IN_ONLY).status_code == 200


def test_saving_someone_without_a_change_cuts_nothing(world, db, pulse_control):
    flask_app, org_id = world
    admin = _signed_in(flask_app, _person(db, org_id, UserRole.ADMIN))
    user = _person(db, org_id)
    theirs = _signed_in(flask_app, user)
    pulse_control()

    assert admin.patch(f"/org/users/{user.id}", json={"role": "member", "is_active": True}).status_code == 200

    assert pulse_control() == []
    assert theirs.get(SIGNED_IN_ONLY).status_code == 200


# --- staff admin site and CLI (app/admin_site/operations.py) ---------------------------------


def test_staff_password_reset_cuts_their_streams(world, db, pulse_control):
    flask_app, org_id = world
    user = _person(db, org_id)
    theirs = _signed_in(flask_app, user)
    pulse_control()

    ops.reset_password(db, org_id, user_id=user.id, actor="test")

    assert pulse_control() == [_cut(user)]
    assert theirs.get(SIGNED_IN_ONLY).status_code == 401


def test_staff_role_change_cuts_their_streams_but_keeps_them_signed_in(world, db, pulse_control):
    flask_app, org_id = world
    _person(db, org_id, UserRole.ADMIN)
    user = _person(db, org_id, UserRole.ADMIN)
    theirs = _signed_in(flask_app, user)
    pulse_control()

    ops.set_user_role(db, org_id, user.id, "member", actor="test")

    assert pulse_control() == [_cut(user)]
    assert theirs.get(SIGNED_IN_ONLY).status_code == 200


def test_staff_deactivation_ends_their_sessions_for_good(world, db, pulse_control):
    flask_app, org_id = world
    user = _person(db, org_id)
    theirs = _signed_in(flask_app, user)
    pulse_control()

    ops.set_user_active(db, org_id, user.id, False, actor="test")
    assert pulse_control() == [_cut(user)]
    ops.set_user_active(db, org_id, user.id, True, actor="test")

    assert theirs.get(SIGNED_IN_ONLY).status_code == 401


@pytest.mark.parametrize("action", ["reset_two_factor", "unlink_google", "forget_devices"])
def test_staff_recovery_actions_end_every_session(world, db, pulse_control, action):
    """Each is what staff do for a lost device or a wrong account: whoever holds it is signed out too."""
    flask_app, org_id = world
    user = _person(db, org_id)
    one, two = _two_devices(flask_app, user)
    _turn_on_totp(db, user)
    _link_google(db, user)
    from app.core.db.repositories.trusted_device_repo import TrustedDeviceRepository

    TrustedDeviceRepository(db).create_trusted_device(
        org_id, user.id, f"token-{uuid4()}", "fingerprint", datetime.now(UTC) + timedelta(days=30)
    )
    db.commit()
    pulse_control()

    getattr(ops, action)(db, org_id, user.id, actor="test")

    assert pulse_control() == [_cut(user)]
    assert one.get(SIGNED_IN_ONLY).status_code == 401
    assert two.get(SIGNED_IN_ONLY).status_code == 401


# --- review of !820: permissions narrowed for many people at once, and a suspended org ----------


def _custom_role_holder(flask_app, db, org_id):
    admin = _signed_in(flask_app, _person(db, org_id, UserRole.ADMIN))
    made = admin.post(
        "/org/roles",
        json={"name": "Cellar door", "base_role": "sales", "permissions": ["sales.view", "inventory.view"]},
    )
    assert made.status_code == 201, made.get_json()
    role_id = made.get_json()["custom_roles"][0]["id"]
    holder = _person(db, org_id, UserRole.SALES)
    db.get(User, holder.id).custom_role_id = role_id
    db.commit()
    return admin, role_id, holder


def test_narrowing_a_custom_roles_permissions_cuts_every_holders_streams(world, db, pulse_control):
    """Like a role change on one person: sessions stay, but streams were granted topics under the old permissions."""
    flask_app, org_id = world
    admin, role_id, holder = _custom_role_holder(flask_app, db, org_id)
    theirs = _signed_in(flask_app, holder)
    pulse_control()

    (role,) = admin.get("/org/roles").get_json()["custom_roles"]
    narrower = {"permissions": ["sales.view"], "seen": seen(role)}
    assert admin.patch(f"/org/roles/{role_id}", json=narrower).status_code == 200

    assert pulse_control() == [_cut(holder)]
    assert theirs.get(SIGNED_IN_ONLY).status_code == 200


def test_renaming_a_custom_role_cuts_nothing(world, db, pulse_control):
    flask_app, org_id = world
    admin, role_id, _holder = _custom_role_holder(flask_app, db, org_id)
    pulse_control()

    assert admin.patch(f"/org/roles/{role_id}", json={"name": "Tasting room"}).status_code == 200

    assert pulse_control() == []


def test_suspending_an_org_cuts_every_stream_in_it(world, db, pulse_control):
    """Flask refuses the suspended org's re-ticket; without the cut its open streams ran on for up to 15 minutes."""
    from app.core.db.models.organisation import OrganisationStatus

    _, org_id = world
    pulse_control()

    ops.set_organisation_status(db, org_id, OrganisationStatus.SUSPENDED, actor="test")
    assert pulse_control() == [{"action": "disconnect", "org": str(org_id)}]

    ops.set_organisation_status(db, org_id, OrganisationStatus.ACTIVE, actor="test")
    assert pulse_control() == []
