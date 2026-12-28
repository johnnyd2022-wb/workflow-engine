"""The password hash and TOTP secret come with a person in the customer app, and never on the admin site
(app/core/db/signin_secrets.py, WB AUDIT-ADMIN-SECRETS)."""

from uuid import uuid4

import pytest
from flask import Flask
from sqlalchemy import func, inspect, select

from app.core.db.models.user import User
from app.core.db.signin_secrets import WITHHELD
from app.core.security.tenant_scope import unscoped
from tests.factories import OrganisationFactory, UserFactory

SECRETS = {"password_hash", "totp_secret"}


@pytest.fixture
def person(db):
    user = UserFactory(org_id=OrganisationFactory().id, email=f"secrets-{uuid4().hex}@example.test")
    user.totp_secret = "JBSWY3DPEHPK3PXP"
    db.commit()
    return user.id


def _app(withheld):
    app = Flask(__name__)
    app.config[WITHHELD] = withheld
    return app


LOOKUPS = {
    "query": lambda db, id: db.query(User).filter(User.id == id).one(),
    "with another column": lambda db, id: db.query(User, func.now()).filter(User.id == id).one()[0],
    "select": lambda db, id: db.execute(select(User).where(User.id == id)).scalar_one(),
    "get": lambda db, id: db.get(User, id),
    "refresh": lambda db, id: _refreshed(db, db.query(User).filter(User.id == id).one()),
}


def _refreshed(db, user):
    db.refresh(user)
    return user


@pytest.mark.parametrize("how", LOOKUPS)
def test_the_customer_app_has_them_after_one_lookup(db, person, how):
    """A second query would be refused where the look-up ran before the organisation was known (Google sign-in)."""
    db.expunge_all()
    with _app(False).app_context(), unscoped():
        user = LOOKUPS[how](db, person)
    assert not SECRETS & inspect(user).unloaded
    assert user.totp_secret == "JBSWY3DPEHPK3PXP"


@pytest.mark.parametrize("how", LOOKUPS)
def test_the_admin_site_never_loads_them(db, person, how):
    db.expunge_all()
    with _app(True).app_context(), unscoped():
        user = LOOKUPS[how](db, person)
    assert inspect(user).unloaded >= SECRETS


def test_a_query_for_other_columns_is_left_alone(db, person):
    with unscoped():
        assert db.query(User.id, User.email).filter(User.id == person).one().id == person
        assert db.query(func.count(User.id)).filter(User.id == person).scalar() == 1
