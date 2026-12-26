"""ACCOUNT-CLOSE: an admin closes the organisation's account; it is erased after the grace period.

Spec: ``wb doc ACCOUNT-CLOSE spec``. Each test names the acceptance criterion it pins.
"""

from __future__ import annotations

import configparser
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pyotp
import pytest
import requests
from click.testing import CliRunner
from sqlalchemy import select

from app.admin_site import operations as ops
from app.core.db import SessionLocal
from app.core.db.models.organisation import Organisation, OrganisationStatus
from app.core.db.models.trusted_device import TrustedDevice
from app.core.db.models.user import User, UserRole
from app.core.db.repositories.trusted_device_repo import TrustedDeviceRepository
from app.core.security.tenant_scope import tenant_scope, unscoped
from app.features.account_closure import erase, service
from app.features.account_closure.models import OrgClosure
from app.features.xero_sync.services.settings import XeroSyncSettings
from app.features.xero_sync.services.worker import XeroSyncWorker
from tests.factories import DEFAULT_TEST_PASSWORD, InventoryItemFactory, OrganisationFactory, UserFactory
from tests.org_purge import purge_orgs

PASSWORD = DEFAULT_TEST_PASSWORD
# Tables that close and reopen write to on purpose: the audit trail and the session's own records.
LOG_TABLES = {"audit_logs", "entity_events", "entity_event_summaries", "revoked_sessions", "cache_generations"}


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
    w.org = OrganisationFactory()
    w.other = OrganisationFactory()
    db.commit()
    w.org_id, w.other_id = w.org.id, w.other.id
    w.org_name, w.other_name = w.org.name, w.other.name
    w.secret = pyotp.random_base32()
    tag = uuid4().hex[:8]
    w.admin = UserFactory(
        org_id=w.org_id,
        email=f"close-admin-{tag}@example.test",
        role=UserRole.ADMIN,
        first_name="Ana",
        last_name="Admin",
    )
    w.admin.totp_secret, w.admin.two_factor_enabled = w.secret, True
    w.member = UserFactory(org_id=w.org_id, email=f"close-member-{tag}@example.test", role=UserRole.MEMBER)
    w.other_admin = UserFactory(org_id=w.other_id, email=f"other-admin-{tag}@example.test", role=UserRole.ADMIN)
    db.commit()
    w.admin_email, w.member_email = w.admin.email, w.member.email
    with flask_app.app_context():
        yield w
    db.rollback()
    with unscoped():
        db.query(OrgClosure).filter(OrgClosure.org_id.in_([w.org_id, w.other_id])).delete(synchronize_session=False)
        db.commit()
    purge_orgs(db, [w.org_id, w.other_id])


def _client(flask_app):
    c = flask_app.test_client()
    c.environ_base["wsgi.url_scheme"] = "https"
    c.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    return c


def _sign_in(w, user, *, secret=None):
    client = _client(w.app)
    resp = client.post("/auth/login", json={"email": user.email, "password": PASSWORD})
    if resp.status_code == 200 and resp.get_json().get("requires_2fa"):
        resp = client.post("/auth/verify-2fa", json={"token": pyotp.TOTP(secret or w.secret).now()})
    assert resp.status_code == 200, resp.data
    return client


def _close(client, w, **overrides):
    body = {"confirm_name": w.org_name, "totp_code": pyotp.TOTP(w.secret).now(), **overrides}
    return client.post("/api/core/account/close", json=body)


def _status(db, org_id):
    db.expire_all()
    with unscoped():
        return db.query(Organisation.status).filter(Organisation.id == org_id).scalar()


def _counts(db, org_id):
    db.rollback()
    return erase.org_row_counts(db, erase.live_schema(db), org_id)


# --- AC1, AC2: who may close, and the confirmation -------------------------------------------------


def test_ac1_a_member_cannot_close(world, db):
    client = _sign_in(world, world.member)
    resp = _close(client, world)
    assert resp.status_code == 403  # the access policy refuses before the route runs (settings.manage)
    assert _status(db, world.org_id) == OrganisationStatus.ACTIVE


@pytest.mark.parametrize("code", [None, "000000"])
def test_ac1_an_admin_without_a_fresh_second_factor_is_refused(world, db, code):
    client = _sign_in(world, world.admin)
    wrong = "000000" if pyotp.TOTP(world.secret).now() != "000000" else "111111"
    resp = _close(client, world, totp_code=None if code is None else wrong)
    assert resp.status_code == 403
    assert resp.get_json()["code"] == "second_factor_required"
    assert _status(db, world.org_id) == OrganisationStatus.ACTIVE


def test_ac1_an_admin_without_two_factor_is_refused(world, db):
    with unscoped():
        user = db.get(User, world.other_admin.id)
    # An admin without 2FA is sent to set it up at sign-in, so the refusal is checked on the service itself.
    with pytest.raises(service.ClosureError) as refused:
        service.close_org(db, user, confirm_name=world.other_name, second_factor_ok=True)
    assert refused.value.status == 403 and refused.value.code == "two_factor_required"
    assert _status(db, world.other_id) == OrganisationStatus.ACTIVE


def test_ac2_the_name_must_match_exactly(world, db):
    client = _sign_in(world, world.admin)
    resp = _close(client, world, confirm_name=world.org_name.upper())
    assert resp.status_code == 400
    assert resp.get_json()["code"] == "name_mismatch"
    assert _status(db, world.org_id) == OrganisationStatus.ACTIVE


def test_ac2_surrounding_spaces_are_ignored(world, db):
    client = _sign_in(world, world.admin)
    assert _close(client, world, confirm_name=f"  {world.org_name} ").status_code == 200
    assert _status(db, world.org_id) == OrganisationStatus.CLOSING


# --- AC3, AC4: closing signs everyone out and refuses sign-in --------------------------------------


def test_ac3_closing_ends_every_session_and_opens_a_closure(world, db):
    member = _sign_in(world, world.member)
    assert member.get("/auth/csrf-token").status_code == 200
    admin = _sign_in(world, world.admin)
    admin_elsewhere = _sign_in(world, world.admin)  # the same admin on another device

    resp = _close(admin, world)
    assert resp.status_code == 200, resp.data

    assert member.get("/auth/csrf-token").status_code == 401
    assert admin.get("/auth/csrf-token").status_code == 401  # the closer is signed out too
    # Admins may sign in again to reopen, but a session from before the closure still ends.
    assert admin_elsewhere.get("/auth/csrf-token").status_code == 401
    assert _status(db, world.org_id) == OrganisationStatus.CLOSING
    closure = service.open_closure(db, world.org_id)
    assert closure.closed_by_user_id == world.admin.id
    assert closure.grace_until - closure.closed_at == timedelta(days=30)


def test_ac4_members_are_told_the_account_is_closed_only_with_the_right_password(world, db):
    _close(_sign_in(world, world.admin), world)
    client = _client(world.app)

    right = client.post("/auth/login", json={"email": world.member_email, "password": PASSWORD})
    assert right.status_code == 403
    assert right.get_json() == {"error": "This account is closed.", "code": "account_closed"}

    wrong = client.post("/auth/login", json={"email": world.member_email, "password": "not-it-at-all"})
    assert wrong.status_code == 401
    assert "closed" not in wrong.get_json()["error"]


# --- AC5: outside connections are cut -----------------------------------------------------------------


def test_ac5_xero_is_revoked_at_xero_and_the_token_deleted(world, db, monkeypatch):
    from app.features.crm.models.xero_oauth_token import XeroOAuthToken
    from app.features.crm.services.xero_oauth_service import XERO_REVOKE_URL, XeroOAuthService

    with tenant_scope(world.org_id):
        XeroOAuthService(db).store_tokens(
            world.org_id,
            {"access_token": "access", "refresh_token": "refresh-secret", "expires_in": 1800},
            {"id": "conn", "tenantId": f"tenant-{uuid4().hex[:6]}", "tenantName": "Books"},
        )
    calls = []

    def fake_post(url, data=None, **kwargs):
        calls.append((url, data))
        return type("Resp", (), {"status_code": 200})()

    monkeypatch.setattr(requests, "post", fake_post)
    _close(_sign_in(world, world.admin), world)

    assert (XERO_REVOKE_URL, {"token": "refresh-secret"}) in calls
    db.expire_all()
    with unscoped():
        assert db.query(XeroOAuthToken).filter(XeroOAuthToken.org_id == world.org_id).count() == 0


@pytest.mark.parametrize("with_active", [False, True], ids=["pending_only", "active_and_pending"])
def test_ac5_a_pending_xero_selection_is_revoked_and_deleted_too(world, db, monkeypatch, with_active):
    """A first connection to several Xero organisations parks its credentials as a pending selection
    before any connection exists (review !878): those are revoked at Xero and deleted as well."""
    from app.features.crm.models.xero_oauth_token import XeroOAuthToken
    from app.features.crm.models.xero_pending_connection import XeroPendingConnection
    from app.features.crm.services.xero_oauth_service import XERO_REVOKE_URL, XeroOAuthService

    with tenant_scope(world.org_id):
        service = XeroOAuthService(db)
        if with_active:
            service.store_tokens(
                world.org_id,
                {"access_token": "access", "refresh_token": "active-refresh", "expires_in": 1800},
                {"id": "conn", "tenantId": f"tenant-{uuid4().hex[:6]}", "tenantName": "Books"},
            )
        service.stage_selection(
            world.org_id,
            world.admin.id,
            {"access_token": "pending-access", "refresh_token": "pending-refresh", "expires_in": 1800},
            [{"id": "c1", "tenantId": "t1"}, {"id": "c2", "tenantId": "t2"}],
        )
    calls = []

    def fake_post(url, data=None, **kwargs):
        calls.append((url, data))
        return type("Resp", (), {"status_code": 200})()

    monkeypatch.setattr(requests, "post", fake_post)
    resp = _close(_sign_in(world, world.admin), world)
    assert resp.status_code == 200, resp.data
    body = resp.get_json()

    revoked = [d["token"] for u, d in calls if u == XERO_REVOKE_URL]
    assert revoked == (["active-refresh", "pending-refresh"] if with_active else ["pending-refresh"])
    assert body["xero_disconnected"] is True
    db.expire_all()
    with unscoped():
        for model in (XeroOAuthToken, XeroPendingConnection):
            assert db.query(model).filter(model.org_id == world.org_id).count() == 0, model.__name__


def test_ac5_assistant_grants_invites_and_remembered_devices_are_revoked(world, db):
    from app.features.mcp_oauth.models import OAuthClient, OAuthGrant, OAuthToken
    from tests.mcp_oauth.support import make_client, mint_grant

    client_row = make_client(db)
    with tenant_scope(world.org_id):
        grant, _access, _refresh = mint_grant(db, world.member, client_row)
        TrustedDeviceRepository(db).create_trusted_device(
            world.org_id, world.admin.id, uuid4().hex, "fp", datetime.now(UTC) + timedelta(days=30)
        )
        invited = UserFactory(org_id=world.org_id, email=f"invited-{uuid4().hex[:8]}@example.test")
        invited.is_active, invited.invite_token_hash = False, uuid4().hex + uuid4().hex
        invited.invite_expires_at = datetime.now(UTC) + timedelta(days=7)
        db.commit()
    grant_id, invited_id = grant.id, invited.id

    _close(_sign_in(world, world.admin), world)

    db.expire_all()
    with unscoped():
        assert db.get(OAuthGrant, grant_id).revoked_at is not None
        assert (
            db.query(OAuthToken).filter(OAuthToken.grant_id == grant_id, OAuthToken.revoked_at.is_(None)).count() == 0
        )
        assert db.query(TrustedDevice).filter(TrustedDevice.org_id == world.org_id).count() == 0
        assert db.get(User, invited_id).invite_token_hash is None
    db.query(OAuthClient).filter(OAuthClient.id == client_row.id).delete(synchronize_session=False)
    db.commit()


def test_ac5_customer_portal_sessions_and_invites_are_revoked(world, db):
    from app.features.contract_manufacturing.models.portal import PortalInvite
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
    _principal, raw_session = portal_auth.accept_invite(db, {"token": raw_invite, "password": "a-long-portal-password"})
    with tenant_scope(world.org_id):
        pending, _ = portal_auth.issue_invite(
            db, world.org_id, world.admin.id, customer.id, {"email": "second@example.test"}
        )
        db.commit()
    pending_id, customer_id = pending.id, customer.id
    portal_auth.resolve_session(db, raw_session)  # works before closing

    _close(_sign_in(world, world.admin), world)

    with pytest.raises(OrderError):
        portal_auth.resolve_session(db, raw_session)
    with pytest.raises(OrderError) as refused:  # and the portal refuses a new sign-in, generically
        portal_auth.authenticate(
            db, {"customer_id": str(customer_id), "email": "buyer@example.test", "password": "a-long-portal-password"}
        )
    assert refused.value.args[0] == portal_auth.SIGN_IN_FAILED
    db.expire_all()
    with unscoped():
        assert db.get(PortalInvite, pending_id).revoked_at is not None


# --- AC6: Hub and scheduled checks leave it alone ------------------------------------------------------


def test_ac6_a_closing_business_leaves_hub(world, db):
    from app.features.hub.services.liveness import live_org_ids
    from app.features.hub.services.membership import ensure_business_profile

    ops.grant_feature(db, world.org_id, "hub", note="test", actor="test")
    with tenant_scope(world.org_id):
        ensure_business_profile(db, world.org_id)
        db.commit()
    assert world.org_id in live_org_ids(db, {world.org_id})

    _close(_sign_in(world, world.admin), world)

    db.expire_all()
    assert world.org_id not in live_org_ids(db, {world.org_id})


def test_ac6_scheduled_checks_skip_a_closing_business(world, db, monkeypatch):
    from click.testing import CliRunner

    from app.cli.maintenance import warm_system_findings
    from app.features.compliance_checks import system_findings_cache

    _close(_sign_in(world, world.admin), world)
    warmed = []
    monkeypatch.setattr(system_findings_cache, "prewarm", lambda org_id, _db: warmed.append(org_id) or True)

    CliRunner().invoke(warm_system_findings)

    assert world.other_id in warmed  # the job ran
    assert world.org_id not in warmed


# --- AC7: what a closing admin can still reach --------------------------------------------------------


def test_ac7_a_closing_admin_can_only_reopen_read_status_or_export(world, db):
    _close(_sign_in(world, world.admin), world)
    admin = _sign_in(world, world.admin)

    assert admin.get("/api/core/account/closure").get_json()["status"] == "closing"
    page = admin.get("/account/closed")
    assert page.status_code == 200 and b"This account is closed" in page.data and b"Ana Admin" in page.data
    blocked = admin.get("/api/core/processes")
    assert blocked.status_code == 403 and blocked.get_json()["code"] == "account_closed"
    redirected = admin.get("/core/settings")
    assert redirected.status_code == 302 and redirected.headers["Location"].endswith("/account/closed")
    assert admin.get("/api/core/export/records.zip").status_code == 200


def test_suspending_as_the_account_closes_leaves_the_closure_alone(world, db):
    with unscoped():
        stale = db.get(Organisation, world.org_id)
    assert stale.status == OrganisationStatus.ACTIVE  # what staff read just before the customer closed it
    with SessionLocal() as other, unscoped():
        other.query(Organisation).filter(Organisation.id == world.org_id).update({"status": OrganisationStatus.CLOSING})
        other.commit()
    with pytest.raises(ops.AdminOperationError, match="closing"):
        ops.set_organisation_status(db, world.org_id, OrganisationStatus.SUSPENDED, actor="test")
    db.rollback()
    assert _status(db, world.org_id) == OrganisationStatus.CLOSING


@pytest.mark.parametrize("who", ["admin", "member"])
def test_closing_during_the_second_factor_lets_only_an_admin_finish(world, db, who):
    user, secret = getattr(world, who), world.secret
    if who == "member":
        secret = pyotp.random_base32()
        user.totp_secret, user.two_factor_enabled = secret, True
        db.commit()
    waiting = _client(world.app)
    started = waiting.post("/auth/login", json={"email": user.email, "password": PASSWORD})
    assert started.get_json().get("requires_2fa"), started.data
    with unscoped():
        db.query(Organisation).filter(Organisation.id == world.org_id).update({"status": OrganisationStatus.CLOSING})
    now = datetime.now(UTC)
    db.add(
        OrgClosure(
            org_id=world.org_id,
            status="closing",
            closed_by_user_id=world.admin.id,
            closed_at=now,
            grace_until=now + timedelta(days=30),
        )
    )
    db.commit()

    finished = waiting.post("/auth/verify-2fa", json={"token": pyotp.TOTP(secret).now()})
    assert finished.status_code == (200 if who == "admin" else 401), finished.data
    assert waiting.get("/api/core/processes").status_code == (403 if who == "admin" else 401)


# --- AC8, AC9: reopen, the grace period, closing twice ---------------------------------------------------


def test_ac8_reopen_restores_sign_in_and_deletes_nothing(world, db):
    InventoryItemFactory(org_id=world.org_id)
    db.commit()
    before = _counts(db, world.org_id)

    _close(_sign_in(world, world.admin), world)
    admin = _sign_in(world, world.admin)
    resp = admin.post("/api/core/account/reopen")
    assert resp.status_code == 200, resp.data

    assert _status(db, world.org_id) == OrganisationStatus.ACTIVE
    with unscoped():
        closure = db.query(OrgClosure).filter(OrgClosure.org_id == world.org_id).one()
    assert closure.status == "reopened" and closure.reopened_by_user_id == world.admin.id
    assert admin.get("/api/core/processes").status_code == 200
    _sign_in(world, world.member)  # members can sign in again
    after = _counts(db, world.org_id)
    assert {t: n for t, n in after.items() if t not in LOG_TABLES} == {
        t: n for t, n in before.items() if t not in LOG_TABLES
    }


def _second_admin_without_2fa(db, w):
    second = UserFactory(org_id=w.org_id, email=f"close-second-{uuid4().hex[:8]}@example.test", role=UserRole.ADMIN)
    db.commit()
    return second


def test_an_admin_without_two_factor_can_reopen_where_two_factor_is_required(world, db):
    """ACCOUNT-CLOSE-REOPEN-GAPS 1: enrolment lives in Settings, which is shut while the account is closing."""
    world.app.config["REQUIRE_ADMIN_2FA"] = True
    second = _second_admin_without_2fa(db, world)
    _close(_sign_in(world, world.admin), world)

    client = _sign_in(world, second)
    page = client.get("/account/closed")
    assert page.status_code == 200 and b"data-reopen>" in page.data
    # The records still wait for 2FA, so the page doesn't offer a button that would be refused.
    assert b"records.zip" not in page.data and b"set up two-factor authentication" in page.data
    refused = client.get("/api/core/export/records.zip")
    assert refused.status_code == 403 and refused.get_json()["code"] == "two_factor_enrollment_required"
    assert client.get("/api/core/account/closure").get_json()["status"] == "closing"

    assert client.post("/api/core/account/reopen").status_code == 200
    assert _status(db, world.org_id) == OrganisationStatus.ACTIVE
    # Open again, the policy applies in full: nothing but enrolment until 2FA is on.
    assert client.get("/account/closed", headers={"Accept": "text/html"}).location.endswith("enroll2fa=1")
    blocked = client.get("/api/core/processes")
    assert blocked.status_code == 403 and blocked.get_json()["code"] == "two_factor_enrollment_required"


def test_an_admin_with_two_factor_is_still_offered_the_records(world, db):
    world.app.config["REQUIRE_ADMIN_2FA"] = True
    _close(_sign_in(world, world.admin), world)
    page = _sign_in(world, world.admin).get("/account/closed")
    assert b"records.zip" in page.data and b"set up two-factor authentication" not in page.data


@pytest.mark.parametrize("action", ["cancel", "erase", "status"])
def test_staff_get_a_page_not_an_error_when_the_organisation_was_just_erased(world, db, monkeypatch, action):
    """ACCOUNT-CLOSE-REOPEN-GAPS 3: another member of staff erases it while this form is being handled."""
    from tests.test_admin_site import _app, _browser, _signed_in

    _close(_sign_in(world, world.admin), world)
    closure_id = _open_closure_id(db, world.org_id)
    _end_grace(db, world.org_id)
    name = {"cancel": "cancel_closure", "erase": "mark_for_erasing", "status": "set_organisation_status"}[action]
    real = getattr(ops, name)

    def erased_first(*args, **kwargs):
        with SessionLocal() as other:
            service.erase_org(other, world.org_id)
        return real(*args, **kwargs)

    monkeypatch.setattr(ops, name, erased_first)
    app = _app()
    app.config["PROPAGATE_EXCEPTIONS"] = False
    browser = _browser(app)
    _signed_in(browser)
    path = "status" if action == "status" else f"closure/{action}"
    response = browser.post(
        f"/organisations/{world.org_id}/{path}",
        data={"closure_id": str(closure_id), "confirm_name": world.org_name, "status": "active"},
    )
    assert response.status_code == 404 and b"Organisation not found" in response.data


def _end_grace(db, org_id):
    with unscoped():
        closure = db.query(OrgClosure).filter(OrgClosure.org_id == org_id, OrgClosure.status == "closing").one()
        closure.grace_until = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()


def test_ac8_after_the_grace_period_nobody_signs_in_or_reopens(world, db):
    _close(_sign_in(world, world.admin), world)
    admin = _sign_in(world, world.admin)
    _end_grace(db, world.org_id)

    assert admin.post("/api/core/account/reopen").status_code == 401  # the session ends with the grace period
    resp = _client(world.app).post("/auth/login", json={"email": world.admin_email, "password": PASSWORD})
    assert resp.status_code == 403 and resp.get_json()["code"] == "account_closed"
    with unscoped():
        user = db.get(User, world.admin.id)
    with pytest.raises(service.ClosureError) as refused:
        service.reopen_org(db, user)
    assert refused.value.status == 409


def test_ac8_reopening_an_open_account_is_refused(world, db):
    admin = _sign_in(world, world.admin)
    assert admin.post("/api/core/account/reopen").status_code == 409


def test_ac9_closing_twice_is_refused(world, db):
    _close(_sign_in(world, world.admin), world)
    with unscoped():
        user = db.get(User, world.admin.id)
    with pytest.raises(service.ClosureError) as refused:
        service.close_org(db, user, confirm_name=world.org_name, second_factor_ok=True)
    assert refused.value.status == 409
    with unscoped():
        assert db.query(OrgClosure).filter(OrgClosure.org_id == world.org_id).count() == 1


# --- AC10-AC12: the erase ---------------------------------------------------------------------------------


def _seed(db, w):
    """Real rows in many tables, including evidence the database refuses to delete outside the erase."""
    from app.features.contract_manufacturing.services.material_receipts import receive_material
    from app.features.contract_manufacturing.services.orders import ContractOrderService

    with unscoped():
        db.get(Organisation, w.org_id).contract_materials_enabled = True
    db.commit()
    for org_id in (w.org_id, w.other_id):
        InventoryItemFactory(org_id=org_id)
    db.commit()
    with tenant_scope(w.org_id):
        customer = ContractOrderService(db, w.org_id).save_customer({"name": f"Brand {uuid4().hex[:8]}"})
        db.commit()
        receive_material(
            db,
            w.org_id,
            customer.id,
            w.admin.id,
            str(uuid4()),
            {
                "name": "Botanicals",
                "quantity": "10",
                "unit": "kg",
                "supplier": "Grower",
                "supplier_batch_number": "B1",
                "evidence_reference": "Delivery note 1",
            },
        )
        db.commit()


@pytest.fixture
def erasing_on(monkeypatch, tmp_path):
    from app.features.execution.evidence import evidence_storage
    from app.features.process_design.process_docs import process_docs_storage

    monkeypatch.setattr(evidence_storage, "get_storage_root", lambda: tmp_path / "evidence")
    monkeypatch.setattr(process_docs_storage, "get_storage_root", lambda: tmp_path / "process_docs")
    monkeypatch.setenv("ADMIN_DOCUMENTS_ROOT", str(tmp_path / "admin_documents"))
    for name in ("evidence", "process_docs", "admin_documents"):
        (tmp_path / name).mkdir()

    monkeypatch.setattr(service, "erase_enabled", lambda: True)
    return tmp_path


@pytest.mark.parametrize("env", ["local", "test", "prod"])
def test_erasing_is_off_in_every_environment(env):
    """Permanent deletion: Johnny decides when it is turned on. Change this test with that decision."""
    ini = configparser.ConfigParser(interpolation=None)
    ini.read(Path(service.__file__).parents[2] / "config" / f"{env}.ini")
    assert ini.getboolean("account_closure", "erase_enabled") is False


def test_nothing_is_erased_while_it_is_off(world, db, monkeypatch):
    from app.cli.maintenance import erase_closed_accounts

    _close(_sign_in(world, world.admin), world)
    _end_grace(db, world.org_id)
    before = _counts(db, world.org_id)
    assert service.erase_due(db) == (0, 0)
    XeroSyncWorker(settings=XeroSyncSettings(enabled=True)).erase_closed_accounts()
    monkeypatch.setattr("app.cli.maintenance.db_session", SessionLocal)
    by_hand = CliRunner().invoke(erase_closed_accounts)
    assert by_hand.exit_code == 1 and "switched off" in by_hand.output
    assert _counts(db, world.org_id) == before
    assert service.open_closure(db, world.org_id) is not None


def test_the_worker_erases_what_is_due_once_a_day(world, db, erasing_on, monkeypatch):
    runs = []
    real = service.erase_due
    monkeypatch.setattr(service, "erase_due", lambda session: runs.append(1) or real(session))
    _close(_sign_in(world, world.admin), world)
    _end_grace(db, world.org_id)
    worker = XeroSyncWorker(settings=XeroSyncSettings(enabled=False))
    looks = []
    monkeypatch.setattr(worker, "tick", lambda **kw: (looks.append(1), worker.stop() if len(looks) == 2 else None)[1])
    monkeypatch.setattr("app.features.xero_sync.services.worker.POLL_EVERY", 0)
    worker.serve_forever()
    assert len(looks) == 2 and runs == [1]
    assert _counts(db, world.org_id) == {}
    worker._last_erase -= 86400
    worker.erase_closed_accounts()
    assert len(runs) == 2


def test_an_erase_fault_never_stops_the_worker(erasing_on, monkeypatch):
    def broken(_db):
        raise RuntimeError("database away")

    monkeypatch.setattr(service, "erase_due", broken)
    XeroSyncWorker(settings=XeroSyncSettings(enabled=False)).erase_closed_accounts()


def test_ac10_ac12_the_erase_removes_everything_and_keeps_only_a_bare_record(world, db, erasing_on):
    _seed(db, world)
    assert _counts(db, world.org_id).get("contract_material_receipts") == 1  # guarded evidence is there
    other_before = _counts(db, world.other_id)
    _close(_sign_in(world, world.admin), world)
    _end_grace(db, world.org_id)

    assert service.erase_due(db) == (1, 0)

    assert _counts(db, world.org_id) == {}  # every table with an org_id, read from the live schema
    assert _counts(db, world.other_id) == other_before
    with unscoped():
        assert db.get(Organisation, world.org_id) is None
        assert db.get(User, world.other_admin.id) is not None
        closure = db.query(OrgClosure).filter(OrgClosure.org_id == world.org_id).one()
    assert closure.status == "erased" and closure.erased_by == "scheduled"
    assert closure.row_counts["users"] == 2 and closure.row_counts["organisations"] == 1
    record = json.dumps({c.name: str(getattr(closure, c.name)) for c in OrgClosure.__table__.columns}).lower()
    for secret in (world.org_name, world.admin_email, world.member_email, "ana", "botanicals", "brand"):
        assert secret.lower() not in record


def test_ac11_the_erase_waits_for_the_grace_period_and_needs_a_closing_org(world, db, erasing_on):
    with pytest.raises(service.ClosureError):
        service.erase_org(db, world.org_id)  # active
    _close(_sign_in(world, world.admin), world)
    with pytest.raises(service.ClosureError) as early:
        service.erase_org(db, world.org_id)
    assert early.value.code == "grace_not_over"
    assert service.erase_due(db) == (0, 0)
    assert _status(db, world.org_id) == OrganisationStatus.CLOSING


def test_ac11_a_failed_erase_changes_nothing_and_is_retried(world, db, monkeypatch, erasing_on):
    _seed(db, world)
    file = erasing_on / "evidence" / str(world.org_id) / "proof"
    file.parent.mkdir()
    file.touch()
    _close(_sign_in(world, world.admin), world)
    _end_grace(db, world.org_id)
    before = _counts(db, world.org_id)
    real = service.delete_org

    def fail_after_deleting(session, org_id):
        real(session, org_id)
        raise RuntimeError("disk full")

    monkeypatch.setattr(service, "delete_org", fail_after_deleting)
    assert service.erase_due(db) == (0, 1)
    assert file.exists()
    assert _counts(db, world.org_id) == before
    assert service.open_closure(db, world.org_id).status == "closing"

    monkeypatch.setattr(service, "delete_org", real)
    assert service.erase_due(db) == (1, 0)


# --- AC13: staff admin site ------------------------------------------------------------------------------


def test_ac13_staff_cancel_a_closure_or_mark_it_for_the_daily_erase(world, db, erasing_on):
    _close(_sign_in(world, world.admin), world)

    listed, _total = ops.list_organisations(db, status=OrganisationStatus.CLOSING, search=world.org_name)
    assert [o.id for o in listed] == [world.org_id]
    with pytest.raises(ops.AdminOperationError):
        ops.set_organisation_status(db, world.org_id, OrganisationStatus.ACTIVE, actor="staff@example.test")
    db.rollback()

    ops.cancel_closure(db, world.org_id, _open_closure_id(db, world.org_id), actor="staff@example.test")
    assert _status(db, world.org_id) == OrganisationStatus.ACTIVE
    with unscoped():
        cancelled = db.query(OrgClosure).filter(OrgClosure.org_id == world.org_id).one()
    assert cancelled.status == "cancelled" and cancelled.cancelled_by == "staff@example.test"

    _close(_sign_in(world, world.admin), world)
    closure_id = _open_closure_id(db, world.org_id)
    with pytest.raises(ops.AdminOperationError):
        ops.mark_for_erasing(db, world.org_id, closure_id, "not the name", actor="staff@example.test")
    db.rollback()
    before = _counts(db, world.org_id)
    ops.mark_for_erasing(db, world.org_id, closure_id, world.org_name, actor="staff@example.test")
    after = _counts(db, world.org_id)
    assert after.pop("audit_logs") == before.pop("audit_logs") + 1  # the action itself is recorded
    assert after == before  # the staff site deletes nothing
    assert service.erase_due(db) == (1, 0)
    with unscoped():
        assert db.execute(select(Organisation.id).where(Organisation.id == world.org_id)).first() is None
        erased = db.query(OrgClosure).filter(OrgClosure.id == closure_id).one()
    assert erased.status == "erased" and erased.erased_by == "staff@example.test"


def test_a_closure_marked_for_erasing_can_still_be_cancelled_by_staff(world, db, erasing_on):
    """Marking ends the customer's own way back, but until the daily run staff can undo it."""
    file = erasing_on / "evidence" / str(world.org_id) / "proof"
    file.parent.mkdir()
    file.touch()
    _close(_sign_in(world, world.admin), world)
    closure_id = _open_closure_id(db, world.org_id)
    ops.mark_for_erasing(db, world.org_id, closure_id, world.org_name, actor="staff@example.test")
    ops.cancel_closure(db, world.org_id, closure_id, actor="other@example.test")
    assert service.erase_due(db) == (0, 0)
    assert file.exists()
    assert _status(db, world.org_id) == OrganisationStatus.ACTIVE
    with unscoped():
        assert db.query(OrgClosure).filter(OrgClosure.id == closure_id).one().erased_by is None


@pytest.mark.parametrize("on", [False, True])
def test_the_staff_page_says_who_marked_it_and_whether_anything_will_happen(world, db, monkeypatch, on):
    from tests.test_admin_site import _app, _browser, _signed_in

    monkeypatch.setattr(service, "erase_enabled", lambda: on)
    _close(_sign_in(world, world.admin), world)
    closure_id = _open_closure_id(db, world.org_id)
    browser = _browser(_app())
    _signed_in(browser)
    url = f"/organisations/{world.org_id}"
    page = browser.get(url).get_data(as_text=True)
    assert ("Erasing is switched off" in page) is not on
    assert "Marked by" not in page

    form = {"closure_id": str(closure_id), "confirm_name": world.org_name}
    marked = browser.post(f"{url}/closure/erase", data=form)
    page = marked.get_data(as_text=True)
    assert marked.status_code == 200 and "is marked for erasing" in page and "Marked by" in page
    assert ("Next daily run" if on else "Once erasing is turned on") in page
    assert "Cancel closure" in page and "confirm_name" not in page
    with unscoped():
        assert db.query(OrgClosure).filter(OrgClosure.id == closure_id).one().erased_at is None


def _open_closure_id(db, org_id):
    db.expire_all()
    with unscoped():
        return db.query(OrgClosure.id).filter(OrgClosure.org_id == org_id, OrgClosure.status == "closing").scalar()


def test_ac13_a_staff_form_for_an_earlier_closure_cannot_erase_or_cancel_a_later_one(world, db):
    """Review !878: staff open the erase form for closure A; the business reopens and closes again (B) under
    the same name; the old form is submitted. Nothing of B may go."""
    InventoryItemFactory(org_id=world.org_id)
    db.commit()
    _close(_sign_in(world, world.admin), world)
    first = _open_closure_id(db, world.org_id)
    assert _sign_in(world, world.admin).post("/api/core/account/reopen").status_code == 200
    _close(_sign_in(world, world.admin), world)
    second = _open_closure_id(db, world.org_id)
    assert first and second and first != second
    before = _counts(db, world.org_id)

    for stale in (first, "", "not-a-uuid"):
        with pytest.raises(ops.AdminOperationError, match="changed since the page was opened"):
            ops.mark_for_erasing(db, world.org_id, stale, world.org_name, actor="staff@example.test")
        db.rollback()
        with pytest.raises(ops.AdminOperationError, match="changed since the page was opened"):
            ops.cancel_closure(db, world.org_id, stale, actor="staff@example.test")
        db.rollback()

    assert _status(db, world.org_id) == OrganisationStatus.CLOSING
    assert _open_closure_id(db, world.org_id) == second
    assert _counts(db, world.org_id) == before  # every row of the second closure survives


def test_ac13_erase_checks_the_name_under_lock_not_only_on_the_form(world, db):
    """The service is the last line: the right closure with a wrong name, or no confirmation, is refused."""
    _close(_sign_in(world, world.admin), world)
    closure_id = _open_closure_id(db, world.org_id)
    with pytest.raises(service.ClosureError) as refused:
        service.mark_for_erasing(db, world.org_id, actor="staff", closure_id=closure_id, confirm_name="Other")
    assert refused.value.code == "stale_confirmation"
    with pytest.raises(service.ClosureError):
        service.mark_for_erasing(db, world.org_id, actor="staff", closure_id=None, confirm_name=None)
    assert service.open_closure(db, world.org_id).erased_by is None


def test_ac13_erase_reads_the_name_fresh_under_the_lock(world, db, monkeypatch):
    """Review !878: the staff session had already loaded the organisation when it was renamed elsewhere.
    Locking the row does not refresh a loaded object, so the old name still matched."""

    _close(_sign_in(world, world.admin), world)
    closure_id = _open_closure_id(db, world.org_id)
    real = ops.get_organisation

    def loaded_then_renamed(session, org_id):
        org = real(session, org_id)
        assert org.name == world.org_name
        with unscoped(), SessionLocal() as other:
            other.query(Organisation).filter(Organisation.id == world.org_id).update({"name": "Renamed since"})
            other.commit()
        return org

    monkeypatch.setattr(ops, "get_organisation", loaded_then_renamed)
    with pytest.raises(ops.AdminOperationError, match="changed since the page was opened"):
        ops.mark_for_erasing(db, world.org_id, closure_id, world.org_name, actor="staff@example.test")
    db.rollback()
    assert service.open_closure(db, world.org_id).erased_by is None


def test_upload_cleanup_retries_after_commit_and_preserves_other_tenants(world, db, erasing_on):
    from uuid import uuid4

    other = str(uuid4())
    for root in erasing_on.iterdir():
        for tenant in (str(world.org_id), other):
            (root / tenant).mkdir()
            (root / tenant / "proof").touch()
    _close(_sign_in(world, world.admin), world)
    _end_grace(db, world.org_id)
    admin = erasing_on / "admin_documents"
    admin.rename(erasing_on / "offline")
    assert service.erase_due(db) == (1, 1)
    assert not (erasing_on / "evidence" / str(world.org_id)).exists()
    (erasing_on / "offline").rename(admin)
    assert service.erase_due(db) == (0, 0)
    for root in erasing_on.iterdir():
        assert not (root / str(world.org_id)).exists()
        assert (root / other / "proof").exists()
