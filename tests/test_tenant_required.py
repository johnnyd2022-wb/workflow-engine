"""A web request that must belong to an organisation can't read a tenant's table before it is known
(WB GOLIVE-HARDENING). Each route below forgets the organisation on purpose."""

import pytest
from flask import Flask
from sqlalchemy import select

from app.api.middleware.tenant_context import setup_tenant_context
from app.core.db import db_session
from app.core.db.models.organisation import Organisation
from app.core.db.models.user import User
from app.core.db.tenant_filter import TenantContextMissingError
from app.core.security.tenant_scope import is_required, tenant_scope, unscoped
from app.utils.config_loader import Config, config

pytestmark = pytest.mark.tenant_refusals_expected

FORGOTTEN = {
    "read": lambda: db_session.query(User.id).first(),
    "joined": lambda: db_session.query(Organisation.id).join(User, User.org_id == Organisation.id).first(),
    "subquery": lambda: db_session.query(Organisation.id).filter(Organisation.id.in_(select(User.org_id))).first(),
    "update": lambda: db_session.query(User).filter(User.email == "nobody").update({"email": "nobody"}),
    "delete": lambda: db_session.query(User).filter(User.email == "nobody").delete(),
}


@pytest.fixture
def client():
    app = Flask(__name__)
    app.secret_key = "test"  # nosec B105
    app.testing = True
    setup_tenant_context(app)
    for name, statement in FORGOTTEN.items():
        app.add_url_rule(f"/{name}", name, lambda statement=statement: str(statement()))
    app.add_url_rule("/healthcheck", "healthcheck", lambda: str(FORGOTTEN["read"]()))  # a public endpoint

    @app.get("/marked")
    def marked():
        with unscoped():
            FORGOTTEN["read"]()
        return "ok"

    @app.get("/shared")
    def shared():
        return str(db_session.query(Organisation.id).first())  # belongs to no tenant

    yield app.test_client()
    db_session.remove()


@pytest.mark.parametrize("statement", FORGOTTEN)
def test_a_request_that_forgot_the_organisation_is_refused(client, statement):
    with pytest.raises(TenantContextMissingError, match="users"):
        client.get(f"/{statement}")


def test_a_marked_lookup_a_shared_table_and_a_public_endpoint_still_work(client):
    for path in ("/marked", "/shared", "/healthcheck"):
        assert client.get(path).status_code == 200, path


def test_nothing_outside_the_request_is_refused(client, db):
    client.get("/shared")
    assert is_required() is False
    db.query(User.id).first()
    with pytest.raises(TenantContextMissingError):
        client.get("/read")
    db.query(User.id).first()


def test_warn_mode_runs_the_statement(client, monkeypatch):
    monkeypatch.setattr(Config, "tenant_filter_mode", "warn")
    assert client.get("/read").status_code == 200


@pytest.mark.parametrize(
    ("written", "mode"), [("warn", "warn"), (" WARN ", "warn"), ("raise", "raise"), ("off", "raise")]
)
def test_only_the_word_warn_turns_refusing_off(monkeypatch, written, mode):
    monkeypatch.setitem(config.config["security"], "tenant_filter_mode", written)
    assert config.tenant_filter_mode == mode


def test_a_scope_set_by_the_request_is_enough(client):
    with tenant_scope(Organisation.id.type.python_type(int=1)):
        assert db_session.query(User.id).first() is None
