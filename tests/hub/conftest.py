"""Fixtures for Producer Hub tests (spec .agents/specs/producer-hub.md).

A three-business world: A and B are in Hub (entitled, switches on), C is a business without the
``hub`` entitlement. Every client signs in through the real login form, so the tenant middleware,
the access-policy hook and the Hub gate all run exactly as in production.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from uuid import uuid4

import pytest

from app.core.db.models.user import UserRole
from app.core.db.repositories.feature_subscription_repo import FeatureSubscriptionRepository
from tests.factories import DEFAULT_TEST_PASSWORD, OrganisationFactory, UserFactory
from tests.mcp_oauth.support import unique_addr
from tests.org_purge import purge_orgs


@pytest.fixture(scope="module")
def flask_app():
    from app.api.app_factory import create_app

    app = create_app()
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False
    app.config["REQUIRE_ADMIN_2FA"] = False
    return app


@pytest.fixture(autouse=True)
def _no_rate_limits():
    """Rate limits are proven in test_hub_rate_limits.py; everywhere else they'd only add noise."""
    from app.features.hub.routes import api

    was = api.limiter.enabled
    api.limiter.enabled = False
    yield
    api.limiter.enabled = was


@dataclass
class HubWorld:
    app: object
    db: object
    orgs: dict = field(default_factory=dict)
    users: dict = field(default_factory=dict)

    def client(self):
        c = self.app.test_client()
        c.environ_base["wsgi.url_scheme"] = "https"
        c.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
        c.environ_base["REMOTE_ADDR"] = unique_addr()
        return c

    def login(self, who):
        user = self.users[who] if isinstance(who, str) else who
        c = self.client()
        resp = c.post("/auth/login", json={"email": user.email, "password": DEFAULT_TEST_PASSWORD})
        assert resp.status_code == 200, resp.get_json()
        return c

    def add_user(self, org: str, role=UserRole.MEMBER, name: str | None = None, access_expires_at=None):
        user = UserFactory(org_id=self.orgs[org].id, email=f"hub-{org}-{uuid4().hex[:8]}@example.test", role=role)
        if name:
            user.first_name = name
        if access_expires_at is not None:
            user.access_expires_at = access_expires_at
        self.db.commit()
        return user

    def member(self, client) -> dict:
        resp = client.get("/api/hub/me")
        assert resp.status_code == 200, resp.get_json()
        return resp.get_json()

    def entitle(self, org: str, on: bool = True):
        repo = FeatureSubscriptionRepository(self.db)
        if on:
            repo.grant(self.orgs[org].id, "hub")
        else:
            repo.revoke(self.orgs[org].id, "hub")

    def switch(self, org: str, switch: str, value):
        from app.features.hub.services.switches import set_switch

        set_switch(self.db, self.orgs[org].id, switch, value, actor="test")


@pytest.fixture
def hub(db, flask_app):
    w = HubWorld(app=flask_app, db=db)
    for key in ("a", "b", "c"):
        w.orgs[key] = OrganisationFactory()
    db.commit()
    w.entitle("a")
    w.entitle("b")
    w.users["a_admin"] = w.add_user("a", UserRole.ADMIN, "Ada")
    w.users["a_staff"] = w.add_user("a", UserRole.MEMBER, "Alex")
    w.users["a_sales"] = w.add_user("a", UserRole.SALES, "Sam")
    w.users["a_auditor"] = w.add_user("a", UserRole.AUDITOR, "Audrey")
    w.users["b_admin"] = w.add_user("b", UserRole.ADMIN, "Bea")
    w.users["b_staff"] = w.add_user("b", UserRole.MEMBER, "Ben")
    w.users["c_admin"] = w.add_user("c", UserRole.ADMIN, "Cy")
    ids = [o.id for o in w.orgs.values()]
    with flask_app.app_context():
        yield w
    db.rollback()
    purge_orgs(db, ids)


@pytest.fixture
def platform_admin(hub):
    """Make B's admin a platform Hub admin (the CLI path is tested in test_hub_cli.py)."""
    from app.features.hub.models import HubPlatformAdmin

    user = hub.users["b_admin"]
    hub.db.add(HubPlatformAdmin(user_id=user.id, org_id=user.org_id, granted_by="test"))
    hub.db.commit()
    return user


def offer_payload(**overrides):
    body = {
        "title": "Member price on Autumn Gin",
        "kind": "member_price",
        "product_name": "Autumn Gin 700ml",
        "price": "45.00",
        "currency": "NZD",
        "order_mode": "order_request",
    }
    body.update(overrides)
    return body
