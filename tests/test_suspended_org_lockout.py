"""SUSPENDED-ORG-LOCKOUT: a suspended organisation's people are locked out on every path.

Before this fix only Google sign-in, passwordless passkeys, the assistant (MCP), Hub and the
admin-site Pulse cut looked at the organisation's status. Password sign-in, the 2FA step after
it, existing sessions (and so the live-updates ticket) and the contract portal did not.

Paths already pinned elsewhere, not repeated here:
- Google sign-in: tests/test_google_sign_in.py (the suspended-org case at "status = SUSPENDED").
- Passwordless passkey: tests/test_passkeys_passwordless.py (``{"status": OrganisationStatus.SUSPENDED}``).
- Assistant / MCP bearer token: tests/mcp_oauth/test_bearer.py (suspended org -> 401).
- Hub: tests/hub/test_hub_access.py (suspended org refused, and left out of the directory).
"""

from uuid import uuid4

import pyotp
import pytest

from app.admin_site import operations as ops
from app.core.db.models.organisation import Organisation, OrganisationStatus
from app.core.db.models.user import User, UserRole
from app.core.security.tenant_scope import tenant_scope, unscoped
from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory, UserFactory
from tests.org_purge import purge_orgs

PASSWORD = DEFAULT_TEST_PASSWORD
SIGNED_IN_ONLY = "/auth/csrf-token"


class World:
    pass


@pytest.fixture
def world(db):
    from app.api.app_factory import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    flask_app.config["WTF_CSRF_ENABLED"] = False
    w = World()
    w.app = flask_app
    org = OrganisationFactory()
    db.commit()
    w.org_id = org.id
    tag = uuid4().hex[:8]
    w.secret = pyotp.random_base32()
    w.member = UserFactory(org_id=w.org_id, email=f"susp-member-{tag}@example.test", role=UserRole.MEMBER)
    w.admin = UserFactory(org_id=w.org_id, email=f"susp-admin-{tag}@example.test", role=UserRole.ADMIN)
    w.admin.totp_secret, w.admin.two_factor_enabled = w.secret, True
    db.commit()
    w.member_email, w.admin_email = w.member.email, w.admin.email
    with flask_app.app_context():
        yield w
    db.rollback()
    purge_orgs(db, [w.org_id])


def _client(flask_app):
    c = flask_app.test_client()
    c.environ_base["wsgi.url_scheme"] = "https"
    c.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    return c


def _sign_in(w, email, *, with_2fa=False):
    client = _client(w.app)
    resp = client.post("/auth/login", json={"email": email, "password": PASSWORD})
    if with_2fa:
        assert resp.get_json().get("requires_2fa"), resp.data
        resp = client.post("/auth/verify-2fa", json={"token": pyotp.TOTP(w.secret).now()})
    assert resp.status_code == 200, resp.data
    assert client.get(SIGNED_IN_ONLY).status_code == 200
    return client


def _suspend(db, w):
    ops.set_organisation_status(db, w.org_id, OrganisationStatus.SUSPENDED, actor="test")


def _reactivate(db, w):
    ops.set_organisation_status(db, w.org_id, OrganisationStatus.ACTIVE, actor="test")


def _status(db, org_id):
    db.expire_all()
    with unscoped():
        return db.query(Organisation.status).filter(Organisation.id == org_id).scalar()


# --- password sign-in ---------------------------------------------------------------------------------


def test_password_sign_in_is_refused_for_a_suspended_org(world, db):
    _suspend(db, world)
    client = _client(world.app)

    right = client.post("/auth/login", json={"email": world.member_email, "password": PASSWORD})
    assert right.status_code == 403
    assert right.get_json()["code"] == "org_suspended"
    assert client.get(SIGNED_IN_ONLY).status_code == 401  # no session was made

    # A wrong password gets the usual answer: suspension is said only to someone who knows the password.
    wrong = client.post("/auth/login", json={"email": world.member_email, "password": "not-the-password"})
    assert wrong.status_code == 401
    assert "suspend" not in wrong.get_json()["error"].lower()


def test_sign_in_works_again_once_the_org_is_reactivated(world, db):
    _suspend(db, world)
    _reactivate(db, world)
    _sign_in(world, world.member_email)


# --- the 2FA step after the password (TOTP and passkey share it) -----------------------------------------


def test_a_sign_in_waiting_for_its_second_factor_cannot_finish_once_suspended(world, db):
    client = _client(world.app)
    started = client.post("/auth/login", json={"email": world.admin_email, "password": PASSWORD})
    assert started.get_json().get("requires_2fa"), started.data
    _suspend(db, world)

    passkey = client.post("/auth/passkey/options", json={})
    assert passkey.status_code != 200  # no passkey challenge for a suspended org
    finished = client.post("/auth/verify-2fa", json={"token": pyotp.TOTP(world.secret).now()})
    assert finished.status_code == 401
    assert client.get(SIGNED_IN_ONLY).status_code == 401


# --- existing sessions ---------------------------------------------------------------------------------


def test_an_existing_session_ends_on_its_next_request(world, db):
    member = _sign_in(world, world.member_email)
    admin = _sign_in(world, world.admin_email, with_2fa=True)
    _suspend(db, world)

    assert member.get(SIGNED_IN_ONLY).status_code == 401
    assert admin.get("/api/core/processes").status_code == 401
    # Ended, not paused: reactivating does not bring back a session from before the suspension.
    _reactivate(db, world)
    assert member.get(SIGNED_IN_ONLY).status_code == 401


def test_a_session_unused_during_the_suspension_stays_ended_after_reactivation(world, db):
    member = _sign_in(world, world.member_email)
    _suspend(db, world)
    _reactivate(db, world)  # the session made no request while suspended
    assert member.get(SIGNED_IN_ONLY).status_code == 401


def test_a_session_ends_however_the_org_came_to_be_suspended(world, db):
    """The status alone shuts the door: no session bump needed (a soft delete, a script, a restore)."""
    from app.core.db.repositories.organisation_repo import OrganisationRepository

    member = _sign_in(world, world.member_email)
    with unscoped():
        assert OrganisationRepository(db).delete_org(world.org_id)  # sets SUSPENDED, bumps nothing
    assert member.get(SIGNED_IN_ONLY).status_code == 401


def test_live_updates_refuse_a_ticket_to_a_suspended_org(world, db):
    member = _sign_in(world, world.member_email)
    _suspend(db, world)
    assert member.post("/api/realtime/ticket", json={}).status_code == 401


# --- the organisation cannot lift its own suspension --------------------------------------------------------


@pytest.mark.parametrize("status", ["active", "suspended"])
def test_an_org_admin_cannot_change_the_org_status(world, db, status):
    admin = _sign_in(world, world.admin_email, with_2fa=True)
    resp = admin.patch("/org", json={"status": status})
    assert resp.status_code == 403
    assert resp.get_json()["code"] == "status_managed_by_staff"
    assert _status(db, world.org_id) == OrganisationStatus.ACTIVE


# --- contract portal ----------------------------------------------------------------------------------------


def test_the_contract_portal_is_shut_for_a_suspended_org(world, db):
    from app.features.contract_manufacturing.services import portal_auth
    from app.features.contract_manufacturing.services.orders import ContractOrderService, OrderError

    with unscoped():
        db.get(Organisation, world.org_id).contract_materials_enabled = True
    db.commit()
    with tenant_scope(world.org_id):
        customer = ContractOrderService(db, world.org_id).save_customer({"name": f"Brand {uuid4().hex[:6]}"})
        db.commit()
        _invite, raw_invite = portal_auth.issue_invite(
            db, world.org_id, world.admin.id, customer.id, {"email": "buyer@example.test"}
        )
        db.commit()
    customer_id = customer.id
    _principal, raw_session = portal_auth.accept_invite(db, {"token": raw_invite, "password": "a-long-portal-password"})
    db.commit()
    portal_auth.resolve_session(db, raw_session)  # works while active
    db.commit()
    sign_in = {"customer_id": str(customer_id), "email": "buyer@example.test", "password": "a-long-portal-password"}

    _suspend(db, world)

    with pytest.raises(OrderError):
        portal_auth.resolve_session(db, raw_session)
    db.rollback()
    with pytest.raises(OrderError) as refused:
        portal_auth.authenticate(db, sign_in)
    assert refused.value.args[0] == portal_auth.SIGN_IN_FAILED  # the generic answer
    db.rollback()
    with unscoped():
        user = db.get(User, world.admin.id)
        assert user is not None  # nothing about the org's own people changed
