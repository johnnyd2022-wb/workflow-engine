"""DEMO-RESET: the admin site's Demo page builds and resets the two demo businesses, and can delete
nothing else. Real PostgreSQL, through the real pages."""

import html
import re
import sys
import uuid

import pytest

from app.admin_site import demo
from app.admin_site.demo_companies import ESTABLISHED, NEW
from app.admin_site.models import DemoOrganisation
from app.admin_site.settings import load_settings
from app.core.db import SessionLocal
from app.core.db.models.audit_log import AuditLog
from app.core.db.models.inventory_item import InventoryItem
from app.core.db.models.organisation import Organisation
from app.core.db.models.user import User
from app.core.db.repositories.organisation_repo import OrganisationRepository
from app.core.security.auth_service import AuthService
from app.core.security.tenant_scope import unscoped
from app.utils.config_loader import config
from tests.factories import DEFAULT_TEST_PASSWORD
from tests.org_purge import org_row_counts, purge_orgs
from tests.test_admin_site import JOHNNY, _app, _browser, _signed_in


@pytest.fixture
def browser(db):
    browser = _browser(_app(demo_reset=True))
    _signed_in(browser)
    yield browser
    db.rollback()
    with unscoped():
        purge_orgs(db, [org_id for (org_id,) in db.query(DemoOrganisation.org_id)])


def _demo(db, company):
    db.rollback()
    db.expire_all()
    with unscoped():
        return db.query(DemoOrganisation).filter_by(company=company.key, state="ready").one_or_none()


def _reset(browser, company, replaces="", confirm=None):
    return browser.post(
        f"/demo/{company.key}/reset",
        data={"replaces": str(replaces), "confirm_name": company.title if confirm is None else confirm},
    )


def _password(response) -> str:
    return html.unescape(re.search(r"<code>(.+?)</code>", response.get_data(as_text=True)).group(1))


def _exists(db, org_id) -> bool:
    db.rollback()
    with unscoped():
        return db.query(Organisation.id).filter(Organisation.id == org_id).first() is not None


# ── Off unless switched on ─────────────────────────────────────────────────────


def test_every_shipped_setting_is_off():
    assert load_settings(config).demo_reset is False


@pytest.mark.parametrize(("environment", "allowed"), [("local", True), ("test", True), ("prod", False), ("", False)])
def test_the_switch_never_works_in_production(monkeypatch, environment, allowed):
    monkeypatch.setenv("ADMIN_DEMO_RESET", "on")
    monkeypatch.setenv("ADMIN_FLASK_SECRET_KEY", "a-demo-reset-test-key-" + "y" * 32)
    monkeypatch.setattr(config, "environment", environment)
    assert load_settings(config).demo_reset is allowed


def test_switched_off_there_is_no_button_and_no_route(db):
    browser = _browser(_app())
    _signed_in(browser)
    page = browser.get("/demo").get_data(as_text=True)
    assert "switched off here" in page
    assert "/reset" not in page
    assert _reset(browser, NEW).status_code == 404
    assert _demo(db, NEW) is None


def test_only_a_signed_in_admin_can_reset(db):
    assert _reset(_browser(_app(demo_reset=True)), NEW).status_code in (302, 401, 403)
    assert _demo(db, NEW) is None


# ── Building ───────────────────────────────────────────────────────────────────


def test_the_established_business_is_built_as_a_deployed_site_would(browser, db, monkeypatch):
    """The image has no tests/ folder and no dev packages (.dockerignore, `uv sync` without extras)."""
    for missing in ("tests.factories", "tests.org_purge", "factory", "playwright"):
        monkeypatch.setitem(sys.modules, missing, None)
    response = _reset(browser, ESTABLISHED)
    page = response.get_data(as_text=True)
    assert response.status_code == 200, page
    assert "Harbour Spirits is ready" in page

    built = _demo(db, ESTABLISHED)
    assert built.built_by == JOHNNY
    with unscoped():
        assert db.get(Organisation, built.org_id).name == ESTABLISHED.name
        assert db.query(InventoryItem).filter_by(org_id=built.org_id).count() > 10
        people = db.query(User).filter_by(org_id=built.org_id).all()
        admin = next(person for person in people if person.email == ESTABLISHED.email)
        assert AuthService.verify_password(_password(response), admin.password_hash)
        # The test factories' password is in the repository: on a public site it would be a way in.
        assert len(people) > 1
        assert not any(AuthService.verify_password(DEFAULT_TEST_PASSWORD, person.password_hash) for person in people)
        entry = db.query(AuditLog).filter_by(org_id=built.org_id, action="platform_admin.reset_demo").one()
    assert entry.meta_data["platform_admin"] == JOHNNY


def test_a_reset_replaces_that_demo_and_nothing_else(browser, db):
    first_password = _password(_reset(browser, NEW))
    old = _demo(db, NEW).org_id
    with unscoped():
        db.query(User).filter_by(org_id=old).one().first_name = "Changed in the demo"
        db.commit()
        # A customer may call their business anything.
        lookalike = OrganisationRepository(db).create_org(f"{NEW.name} {uuid.uuid4().hex[:6]}").id
    before = org_row_counts(db, [lookalike])
    assert before

    response = _reset(browser, NEW, replaces=old)
    assert response.status_code == 200
    new = _demo(db, NEW).org_id
    assert new != old
    assert not _exists(db, old)
    assert org_row_counts(db, [old]) == {}
    with unscoped():
        user = db.query(User).filter_by(email=NEW.email).one()
    assert user.org_id == new
    assert user.first_name is None
    assert AuthService.verify_password(_password(response), user.password_hash)
    assert not AuthService.verify_password(first_password, user.password_hash)
    assert org_row_counts(db, [lookalike]) == before


# ── Refusals ───────────────────────────────────────────────────────────────────


def test_a_form_sent_twice_or_without_the_name_resets_nothing(browser, db):
    _reset(browser, NEW)
    org_id = _demo(db, NEW).org_id
    twice = _reset(browser, NEW)  # the "Set up" form again: it was shown for no demo
    assert twice.status_code == 400
    assert "already been reset" in twice.get_data(as_text=True)
    unnamed = _reset(browser, NEW, replaces=org_id, confirm="kowhai")
    assert unnamed.status_code == 400
    assert "exactly to reset it" in unnamed.get_data(as_text=True)
    assert _demo(db, NEW).org_id == org_id


def test_an_organisation_with_the_demos_name_that_we_did_not_build_is_left_alone(browser, db):
    with unscoped():
        theirs = OrganisationRepository(db).create_org(NEW.name).id
    response = _reset(browser, NEW, replaces=theirs)
    assert response.status_code == 400
    response = _reset(browser, NEW)
    assert response.status_code == 400
    assert "it was left alone" in response.get_data(as_text=True)
    assert _exists(db, theirs)
    assert _demo(db, NEW) is None
    purge_orgs(db, [theirs])  # its name would block the other tests' demo


@pytest.mark.parametrize("fails_in", ["build", "swap"])
def test_a_build_that_fails_leaves_the_working_demo(browser, db, monkeypatch, fails_in):
    _reset(browser, NEW)
    org_id = _demo(db, NEW).org_id
    organisations = _named_like_the_demo(db)
    from scripts import demo_orgs

    if fails_in == "build":
        # After the organisation exists and is saved, as a failing seed would be.
        monkeypatch.setattr(demo_orgs.ui_shots, "seed_user", lambda *a, **k: 1 / 0)
    else:
        monkeypatch.setattr(demo, "delete_org", _delete_all_but(demo.delete_org, org_id))
    response = _reset(browser, NEW, replaces=org_id)
    assert response.status_code == 400
    assert "The demo you had is unchanged" in response.get_data(as_text=True)
    assert _demo(db, NEW).org_id == org_id
    with unscoped():
        assert db.query(User).filter_by(email=NEW.email).one().org_id == org_id
        assert db.query(DemoOrganisation).filter_by(company=NEW.key).count() == 1
    assert _named_like_the_demo(db) == organisations


def _named_like_the_demo(db) -> set:
    with unscoped():
        return {org_id for (org_id,) in db.query(Organisation.id).filter(Organisation.name.startswith(NEW.name))}


def _delete_all_but(delete, kept):
    def wrapped(session, org_id):
        if org_id == kept:
            raise RuntimeError("a row of another organisation is linked to it")
        return delete(session, org_id)

    return wrapped


def test_what_a_stopped_server_left_half_built_is_cleared_by_the_next_reset(browser, db):
    with unscoped():
        half = OrganisationRepository(db).create_org(f"{NEW.name} half").id
        db.add(DemoOrganisation(org_id=half, company=NEW.key, state="building", built_by=JOHNNY))
        db.commit()
    assert _reset(browser, NEW).status_code == 200
    assert not _exists(db, half)


def test_two_resets_at_once_do_not_run_together(browser, db):
    with SessionLocal() as other:
        assert other.execute(demo._LOCK).scalar()
        response = _reset(browser, NEW)
        assert response.status_code == 400
        assert "being built right now" in response.get_data(as_text=True)
    assert _demo(db, NEW) is None
    assert _reset(browser, NEW).status_code == 200
