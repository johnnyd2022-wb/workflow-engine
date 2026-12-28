"""The admin site's database role: a real sign-in as it, what works, and what Postgres refuses."""

import base64
import hashlib
import hmac
import runpy
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import psycopg2
import psycopg2.errors
import psycopg2.extensions
import pytest
from click.testing import CliRunner
from psycopg2 import sql
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.admin_site.db_role import COLUMNS, ROLE, TABLES, RoleError, apply_role, require_restricted_role
from app.core.db import engine
from app.core.db.models.organisation import Organisation, OrganisationStatus
from app.core.security.tenant_scope import unscoped
from app.features.account_closure.models import OrgClosure
from app.features.account_closure.service import erase_org
from app.utils.config_loader import config
from tests.admin_db_role.conftest import one_worker_at_a_time
from tests.factories import OrganisationFactory

# The admin site's own fixtures: a signed-in browser on the real app.
from tests.test_admin_site import _signed_in, created, org, site  # noqa: F401

PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


@pytest.fixture(autouse=True)
def alone_with_the_role(role_password):
    with one_worker_at_a_time():
        yield


@pytest.fixture
def owner():
    """A connection as the database owner that is always rolled back."""
    conn = engine.raw_connection()
    try:
        yield conn.driver_connection
    finally:
        conn.rollback()
        conn.close()


@pytest.fixture
def login(role_password):
    """An engine that signs in as the role with its password, like the deployed site."""
    own = create_engine(make_url(engine.url).set(username=ROLE, password=role_password))
    yield own
    own.dispose()


@pytest.fixture
def signed_in(login):
    conn = login.raw_connection()
    try:
        yield conn.driver_connection
    finally:
        conn.rollback()
        conn.close()


def _closure(org_id, days=30):
    grace_until = datetime.now(UTC) + timedelta(days=days)
    return OrgClosure(id=uuid4(), org_id=org_id, closed_by_user_id=uuid4(), status="closing", grace_until=grace_until)


def _refused(conn, statement, *args):
    with conn.cursor() as cur, pytest.raises(psycopg2.errors.InsufficientPrivilege):
        cur.execute(statement, args)
    conn.rollback()


# ── What works ─────────────────────────────────────────────────────────────────


def test_the_role_reads_every_table_on_its_list_and_passes_the_start_up_check(signed_in):
    require_restricted_role(signed_in)
    with signed_in.cursor() as cur:
        for table, grants in TABLES.items():
            if "SELECT" not in grants:
                _refused(signed_in, f'SELECT * FROM public."{table}" LIMIT 1')
                continue
            cur.execute(f'SELECT * FROM public."{table}" LIMIT 1')
        cur.execute("SELECT org_id, is_valid FROM xero_oauth_tokens LIMIT 1")


def test_the_system_page_works(site, admin_requests_use_the_role):  # noqa: F811
    _, browser = site
    _signed_in(browser)
    assert browser.get("/system").status_code == 200
    assert any("alembic_version" in statement for statement in admin_requests_use_the_role)


def test_cancelling_a_closure_works_from_the_site(site, org, db, admin_requests_use_the_role):  # noqa: F811
    _, browser = site
    closure = _closure(org.id)
    with unscoped():
        db.query(Organisation).filter_by(id=org.id).update({"status": OrganisationStatus.CLOSING})
        db.add(closure)
        db.commit()
        _signed_in(browser)
        try:
            response = browser.post(f"/organisations/{org.id}/closure/cancel", data={"closure_id": str(closure.id)})
            assert response.status_code in (200, 302, 303), response.text
            db.expire_all()
            assert db.get(OrgClosure, closure.id).status == "cancelled"
            assert db.get(Organisation, org.id).status == OrganisationStatus.ACTIVE
        finally:
            db.query(OrgClosure).filter_by(id=closure.id).delete()
            db.commit()


def test_marking_a_closing_organisation_to_be_erased_works_from_the_site(site, org, db, admin_requests_use_the_role):  # noqa: F811
    _, browser = site
    closure = _closure(org.id)
    with unscoped():
        db.query(Organisation).filter_by(id=org.id).update({"status": OrganisationStatus.CLOSING})
        db.add(closure)
        db.commit()
        _signed_in(browser)
        try:
            response = browser.post(
                f"/organisations/{org.id}/closure/erase",
                data={"closure_id": str(closure.id), "confirm_name": db.get(Organisation, org.id).name},
            )
            assert response.status_code in (200, 302, 303), response.text
            db.expire_all()
            marked = db.get(OrgClosure, closure.id)
            assert marked.erased_by and marked.grace_until <= datetime.now(UTC)
            assert db.get(Organisation, org.id) is not None  # marked, not erased
        finally:
            db.query(OrgClosure).filter_by(id=closure.id).delete()
            db.commit()


def test_the_demo_page_lists_the_demos_and_says_it_cannot_reset_them(db, admin_requests_use_the_role):
    from tests.test_admin_demo_reset import NEW, _app, _browser, _reset

    browser = _browser(_app(demo_reset=True))
    _signed_in(browser)
    page = browser.get("/demo")
    assert page.status_code == 200
    assert NEW.title in page.text and "/reset" not in page.text
    organisations = db.query(Organisation).count()
    refused = _reset(browser, NEW)
    assert refused.status_code == 400 and "database login" in refused.text
    db.expire_all()
    assert db.query(Organisation).count() == organisations


# ── What is refused ────────────────────────────────────────────────────────────


def test_every_other_table_is_refused(signed_in, owner):
    with owner.cursor() as cur:
        cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        others = {name for (name,) in cur.fetchall()} - set(TABLES)
        assert len(others) > 100
        cur.execute(
            "SELECT t, p FROM unnest(%s::text[]) t, unnest(%s::text[]) p "
            "WHERE has_table_privilege(%s, format('public.%%I', t), p)",
            (sorted(others), list(PRIVILEGES), ROLE),
        )
        assert cur.fetchall() == []
    for table in sorted(others):
        _refused(signed_in, f'SELECT * FROM public."{table}" LIMIT 1')
        _refused(signed_in, f'DELETE FROM public."{table}"')


def test_the_listed_tables_give_exactly_what_is_listed(owner, role_password):
    with owner.cursor() as cur:
        for table, listed in TABLES.items():
            cur.execute(
                "SELECT p FROM unnest(%s::text[]) p WHERE has_table_privilege(%s, %s, p)",
                (list(PRIVILEGES), ROLE, f"public.{table}"),
            )
            assert {row[0] for row in cur.fetchall()} == set(listed), table
        for table, listed in COLUMNS.items():
            cur.execute(
                "SELECT p, a.attname FROM pg_attribute a, unnest(ARRAY['INSERT', 'UPDATE', 'SELECT']) p "
                "WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped "
                "AND has_column_privilege(%s, a.attrelid, a.attnum, p) AND NOT has_table_privilege(%s, a.attrelid, p)",
                (f"public.{table}", ROLE, ROLE),
            )
            assert set(cur.fetchall()) == {(p, column) for p, columns in listed.items() for column in columns}, table


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT password_hash FROM users",
        "SELECT totp_secret FROM users",
        "SELECT encrypted_code FROM two_factor_backup_codes",
        "SELECT access_token_encrypted FROM xero_oauth_tokens",
        "SELECT refresh_token_encrypted FROM xero_oauth_tokens",
        "UPDATE audit_logs SET action = 'x'",
        "DELETE FROM audit_logs",
        "DELETE FROM admin_access_events",
        "UPDATE admin_access_events SET email = 'x'",
        "SELECT total FROM xero_invoices",
        "SELECT payment_instructions FROM sales_invoice_settings",
        "UPDATE org_billing SET issuer_contact_id = gen_random_uuid()",
        "UPDATE inventory_items SET quantity = 0",
        "UPDATE organisations SET go_live_date = NULL",
        "UPDATE organisations SET multiple_sites_enabled = true",
        "UPDATE users SET org_id = gen_random_uuid()",
        "UPDATE users SET custom_role_id = NULL",
        "UPDATE users SET session_timeout_minutes = 1000000",
        "UPDATE org_closures SET org_id = gen_random_uuid()",
        "DELETE FROM org_closures",
        "INSERT INTO org_closures (id) VALUES (gen_random_uuid())",
        "UPDATE demo_organisations SET state = 'ready'",
        "DELETE FROM demo_organisations",
        "DELETE FROM organisations",
        "DELETE FROM users",
        "CREATE TABLE public.not_allowed (id int)",
        "TRUNCATE users",
        "SELECT rolpassword FROM pg_authid",
        "CREATE ROLE not_allowed",
        "SET ROLE workflow_rw",
        "COPY (SELECT 1) TO PROGRAM 'true'",
    ],
)
def test_what_a_hole_in_the_site_would_reach_for_is_refused(signed_in, statement):
    _refused(signed_in, statement)


def test_erasing_an_organisation_is_refused(login, db):
    """The site can only mark one to be erased; the customer app's daily job does the erasing."""
    organisation = OrganisationFactory()
    organisation.status = OrganisationStatus.CLOSING
    closure = _closure(organisation.id, days=-1)  # due, so only the role stands in the way
    db.add(closure)
    db.commit()
    org_id, closure_id = organisation.id, closure.id
    try:
        with Session(login) as as_role, pytest.raises(Exception) as refusal:
            erase_org(as_role, org_id)
        assert isinstance(refusal.value.orig, psycopg2.errors.InsufficientPrivilege)
        db.expire_all()
        assert db.get(Organisation, org_id) is not None
    finally:
        with unscoped():
            db.query(OrgClosure).filter_by(id=closure_id).delete()
            db.query(Organisation).filter_by(id=org_id).delete()
            db.commit()


# ── Creating it ────────────────────────────────────────────────────────────────


def test_applying_again_takes_away_what_is_no_longer_listed(owner, role_password):
    with owner.cursor() as cur:
        cur.execute(f"GRANT SELECT ON inventory_items TO {ROLE}")
        cur.execute(f"GRANT SELECT (access_token_encrypted) ON xero_oauth_tokens TO {ROLE}")
        cur.execute(f"GRANT pg_read_all_data TO {ROLE}")
        cur.execute(f"ALTER ROLE {ROLE} CREATEROLE")
    owner.commit()
    apply_role(owner, None)
    with owner.cursor() as cur:
        cur.execute(
            "SELECT has_table_privilege(%(r)s, 'inventory_items', 'SELECT'), "
            "has_column_privilege(%(r)s, 'xero_oauth_tokens', 'access_token_encrypted', 'SELECT'), "
            "(SELECT rolcreaterole FROM pg_roles WHERE rolname = %(r)s)",
            {"r": ROLE},
        )
        assert cur.fetchone() == (False, False, False)


def test_the_database_only_ever_sees_a_hash_of_the_password(owner, role_password, monkeypatch):
    sent = []

    class Recording(psycopg2.extensions.cursor):
        def execute(self, query, args=None):
            sent.append(query if isinstance(query, str) else query.as_string(self))
            return super().execute(query, args)

    monkeypatch.setattr(owner, "cursor_factory", Recording, raising=False)
    owner.cursor_factory = Recording
    try:
        apply_role(owner, role_password)
    finally:
        owner.cursor_factory = None
    assert any("PASSWORD 'SCRAM-SHA-256$" in statement for statement in sent)
    assert not any(role_password in statement for statement in sent)


def _password_works(owner, password):
    """Whether the server's stored SCRAM key is this password's: the check it makes at sign-in (RFC 5802)."""
    with owner.cursor() as cur:
        cur.execute("SELECT rolpassword FROM pg_authid WHERE rolname = %s", (ROLE,))
        ((stored,),) = cur.fetchall()
    owner.rollback()
    scheme, rounds_salt, keys = stored.split("$")
    assert scheme == "SCRAM-SHA-256"
    rounds, salt = rounds_salt.split(":")
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(rounds))
    client_key = hmac.digest(salted, b"Client Key", "sha256")
    return hashlib.sha256(client_key).digest() == base64.b64decode(keys.split(":")[0])


def _server_asks_for_passwords():
    """CI's Postgres trusts every connection (POSTGRES_HOST_AUTH_METHOD), so nobody is ever turned away there."""
    wrong = create_engine(make_url(engine.url).set(username=ROLE, password="not-the-password"))
    try:
        wrong.connect().close()
    except OperationalError:
        return True
    finally:
        wrong.dispose()
    return False


def test_putting_the_old_password_back_lets_the_running_site_in_again(owner, login, role_password):
    """A changed password shuts the running site out at once; the runbook's way back is another ``apply``."""
    new = "a-new-password-" + "x" * 32
    assert _password_works(owner, role_password)
    with login.connect():
        pass
    login.dispose()
    try:
        apply_role(owner, new)
        assert _password_works(owner, new) and not _password_works(owner, role_password)
    finally:
        apply_role(owner, role_password)
    assert _password_works(owner, role_password) and not _password_works(owner, new)
    with login.connect():
        pass


def test_a_changed_password_turns_the_running_site_away(owner, login, role_password):
    if not _server_asks_for_passwords():
        pytest.skip("this Postgres trusts every login; the test above checks the stored password instead")
    try:
        apply_role(owner, "a-new-password-" + "x" * 32)
        with pytest.raises(OperationalError, match="password authentication failed"):
            login.connect()
    finally:
        apply_role(owner, role_password)


def test_a_short_password_is_refused_before_anything_changes(owner):
    with pytest.raises(RoleError, match="at least 32"):
        apply_role(owner, "short")


def test_the_start_up_check_refuses_the_customer_apps_login(owner):
    with pytest.raises(RoleError, match="must sign in to the database as workflow_admin"):
        require_restricted_role(owner)


def test_the_deployed_site_does_not_start_on_the_customer_apps_login(monkeypatch):
    monkeypatch.setattr(config, "environment", "test")
    with pytest.raises(RoleError, match="scripts/run_admin.sh"):
        runpy.run_module("app.admin_site.wsgi")


def test_the_start_up_check_names_a_missing_permission(signed_in, owner):
    with owner.cursor() as cur:
        cur.execute(f"REVOKE INSERT ON audit_logs FROM {ROLE}")
    owner.commit()
    try:
        with pytest.raises(RoleError, match="INSERT on audit_logs"):
            require_restricted_role(signed_in)
    finally:
        apply_role(owner, None)


def test_the_command_never_prints_the_password(role_password, monkeypatch):
    from app.cli import cli

    monkeypatch.setenv("ADMIN_DB_PASSWORD", role_password)
    applied = CliRunner().invoke(cli, ["admin-db-role", "apply"])
    assert applied.exit_code == 0 and applied.output == f"{ROLE} is ready.\n"
    checked = CliRunner().invoke(cli, ["admin-db-role", "check"])  # still signed in as the owner here
    assert checked.exit_code == 1 and role_password not in checked.output
    monkeypatch.delenv("ADMIN_DB_PASSWORD")
    assert CliRunner().invoke(cli, ["admin-db-role", "apply"]).exit_code == 1


def test_a_failed_apply_prints_neither_the_password_nor_its_hash(role_password, monkeypatch):
    from app.admin_site import db_role
    from app.cli import cli

    monkeypatch.setenv("ADMIN_DB_PASSWORD", role_password)
    monkeypatch.setitem(db_role.TABLES, "no_such_table", ("SELECT",))
    failed = CliRunner().invoke(cli, ["admin-db-role", "apply"])
    assert failed.exit_code == 1 and "no_such_table" in failed.output
    assert role_password not in failed.output and "SCRAM" not in failed.output


def test_startup_rejects_secret_column_drift(signed_in, owner):
    with owner.cursor() as cur:
        cur.execute(sql.SQL("GRANT SELECT (password_hash) ON users TO {}").format(sql.Identifier(ROLE)))
    owner.commit()
    try:
        with pytest.raises(RoleError, match="sign-in secrets"):
            require_restricted_role(signed_in)
    finally:
        apply_role(owner, None)


def test_support_functions_require_matching_organisation(signed_in, db, org):  # noqa: F811
    from tests.test_admin_site import _admin_of

    person = _admin_of(db, org)
    with signed_in.cursor() as cur:
        cur.execute("SELECT * FROM public.admin_signin_state(%s, %s)", (str(uuid4()), str(person.id)))
        assert cur.fetchall() == []
        cur.execute("SELECT * FROM public.admin_signin_state(%s, %s)", (str(org.id), str(person.id)))
        assert cur.fetchone() == (True, False)
        with pytest.raises(psycopg2.errors.RaiseException, match="Staff identity required"):
            cur.execute("SELECT * FROM public.admin_recovery_codes(%s, %s, '')", (str(org.id), str(person.id)))
