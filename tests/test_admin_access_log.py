"""The staff admin site keeps a record of sign-ins, refusals and sign-outs (WB ADMIN-PLATFORM-LOG)."""

import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from click.testing import CliRunner
from sqlalchemy import or_, text

from app.admin_site import access_log, auth
from app.admin_site.models import AdminAccessEvent
from app.cli import cli
from app.core.db import SessionLocal
from app.core.db.models.tenant_mixin import TenantScoped
from tests.test_admin_site import _app, _browser, _claims, _google_sign_in
from tests.test_site_passkeys import enrol, login, options, staff_site  # noqa: F401


@pytest.fixture(autouse=True)
def visitor(db, monkeypatch):
    """An address of this test's own, so its rows can be told from the real site's in a shared database."""
    ip = "10." + ".".join(str(n) for n in uuid4().bytes[:3])
    too_many = f"too_many_{uuid4().hex[:12]}"
    monkeypatch.setattr(access_log, "get_remote_address", lambda: ip)
    monkeypatch.setattr(access_log, "TOO_MANY", too_many)
    yield ip, too_many
    db.rollback()
    rows(db, (ip, too_many)).delete(synchronize_session=False)
    db.commit()


def rows(db, visitor):
    db.rollback()
    return db.query(AdminAccessEvent).filter(
        or_(AdminAccessEvent.ip == visitor[0], AdminAccessEvent.reason == visitor[1])
    )


@pytest.fixture
def staff():
    return f"staff-{uuid4()}@example.org"


@pytest.fixture
def client(staff):
    return _browser(_app(allowed_emails=frozenset({staff})))


def events(db, visitor):
    found = rows(db, visitor).order_by(AdminAccessEvent.at)
    return [(r.event, r.method, r.reason, r.email) for r in found]


def test_signing_in_and_out_with_google_is_recorded(client, staff, db, monkeypatch, visitor):
    assert _google_sign_in(client, _claims(staff), monkeypatch).status_code == 302
    client.post("/sign-out")
    assert events(db, visitor) == [("signed_in", "google", None, staff), ("signed_out", None, None, staff)]


def test_a_refused_google_account_is_recorded_with_the_reason(client, staff, db, monkeypatch, visitor):
    assert _google_sign_in(client, _claims("stranger@example.com"), monkeypatch).status_code == 403
    assert _google_sign_in(client, _claims(staff, hd=None), monkeypatch).status_code == 403
    assert client.get("/auth/google/callback?state=made-up&code=secret-code").status_code == 400
    assert events(db, visitor) == [
        ("refused", "google", "not_on_list", "stranger@example.com"),
        ("refused", "google", "not_google_authority", staff),
        ("refused", "google", "not_completed", None),
    ]


def test_passkey_sign_ins_and_refusals_are_recorded(staff_site, db, visitor):  # noqa: F811
    app, client, device, claims = staff_site
    email = claims["email"]
    enrol(client, "/passkeys/register", device)
    client.post("/sign-out")
    rows(db, visitor).delete()
    db.commit()

    assert login(client, "/passkeys/login", device).status_code == 200
    client.post("/sign-out")
    assert login(client, "/passkeys/login", device, origin="https://biz-e.app").status_code == 401
    assert client.post("/passkeys/login", json={"credential": {"id": "nonsense"}}).status_code == 401
    db.execute(text("UPDATE admin_identities SET subject = 'someone-else' WHERE email = :e"), {"e": email})
    db.commit()
    assert login(client, "/passkeys/login", device).status_code == 401
    db.execute(text("DELETE FROM admin_passkeys WHERE email = :e"), {"e": email})
    db.commit()
    assert login(client, "/passkeys/login", device).status_code == 401
    assert events(db, visitor) == [
        ("signed_in", "passkey", None, email),
        ("signed_out", None, None, email),
        ("refused", "passkey", "passkey_check_failed", email),
        ("refused", "passkey", "not_completed", None),
        ("refused", "passkey", "passkey_ended", email),
        ("refused", "passkey", "unknown_passkey", None),
    ]


def test_nothing_secret_is_stored(staff_site, db, monkeypatch, visitor):  # noqa: F811
    _app_, client, device, claims = staff_site
    enrol(client, "/passkeys/register", device)
    client.post("/sign-out")
    challenge = options(client, "/passkeys/login")["challenge"]
    assert login(client, "/passkeys/login", device).status_code == 200
    _google_sign_in(_browser(_app_), _claims("stranger@example.com", sub="google-subject"), monkeypatch)
    stored = " ".join(
        str(row) for row in db.execute(text("SELECT * FROM admin_access_events WHERE ip = :ip"), {"ip": visitor[0]})
    )
    assert claims["email"] in stored and "stranger@example.com" in stored
    for secret in ("mock-code", "google-subject", claims["sub"], challenge):
        assert secret not in stored


@pytest.fixture
def broken_log(monkeypatch):
    def fail(*_args):
        raise RuntimeError("the table is gone")

    monkeypatch.setattr(access_log, "_write", fail)


def test_a_log_that_cannot_be_written_keeps_no_staff_out(broken_log, client, staff, db, monkeypatch, visitor):
    assert _google_sign_in(client, _claims(staff), monkeypatch).location == "/organisations"
    assert client.get("/organisations").status_code == 200
    assert client.post("/sign-out").status_code == 302
    assert client.get("/organisations").status_code == 302, "signing out still ends the session"
    assert events(db, visitor) == []


def test_a_log_that_cannot_be_written_lets_nobody_in(broken_log, client, monkeypatch):
    assert _google_sign_in(client, _claims("stranger@example.com"), monkeypatch).status_code == 403
    assert client.get("/organisations").status_code == 302
    assert client.get("/auth/google/callback?state=made-up").status_code == 400
    assert client.get("/organisations").status_code == 302


def test_a_broken_log_changes_no_passkey_result(broken_log, staff_site):  # noqa: F811
    _app_, client, device, _claims_ = staff_site
    enrol(client, "/passkeys/register", device)
    client.post("/sign-out")
    assert login(client, "/passkeys/login", device, origin="https://biz-e.app").status_code == 401
    assert client.get("/organisations").status_code == 302
    assert login(client, "/passkeys/login", device).status_code == 200
    assert client.get("/organisations").status_code == 200


def test_a_table_someone_has_locked_does_not_hold_up_a_sign_in(client, staff, db, visitor, monkeypatch):
    with SessionLocal() as someone_else:
        # The lock ends by itself after 10 seconds, so a sign-in that waits for it fails here, not hangs.
        someone_else.execute(text("SET LOCAL idle_in_transaction_session_timeout = '10s'"))
        someone_else.execute(text("LOCK TABLE admin_access_events IN ACCESS EXCLUSIVE MODE"))
        started = time.monotonic()
        assert _google_sign_in(client, _claims(staff), monkeypatch).status_code == 302
        waited = time.monotonic() - started
    assert 1.5 < waited < 8, "waited for the lock, then gave up"
    assert client.get("/organisations").status_code == 200
    assert events(db, visitor) == []


def test_repeating_a_refusal_adds_to_a_count_not_to_the_table(client, db, monkeypatch, visitor):
    for _ in range(3):
        _google_sign_in(client, _claims("stranger@example.com"), monkeypatch)
    (row,) = rows(db, visitor)
    assert row.attempts == 3 and row.last_at > row.at


def test_different_refusals_stop_filling_the_table_but_are_still_counted(client, staff, db, monkeypatch, visitor):
    monkeypatch.setattr(access_log, "DAILY_REFUSALS", access_log._recent_refusals(db, datetime.now(UTC)) + 3)
    for n in range(8):
        auth.limiter.storage.reset()
        _google_sign_in(client, _claims(f"stranger-{n}@example.com"), monkeypatch)
    found = rows(db, visitor).order_by(AdminAccessEvent.at).all()
    assert [r.email for r in found] == [*(f"stranger-{n}@example.com" for n in range(3)), None]
    assert (found[-1].reason, found[-1].attempts) == (visitor[1], 5)

    # One already in the table keeps its own count, and staff are recorded as usual.
    _google_sign_in(client, _claims("stranger-0@example.com"), monkeypatch)
    _google_sign_in(client, _claims(staff), monkeypatch)
    assert rows(db, visitor).filter_by(email="stranger-0@example.com").one().attempts == 2
    assert events(db, visitor)[-1] == ("signed_in", "google", None, staff)

    rows(db, visitor).update({"last_at": datetime.now(UTC) - timedelta(hours=25)}, synchronize_session=False)
    db.commit()
    _google_sign_in(client, _claims("stranger-9@example.com"), monkeypatch)
    assert events(db, visitor)[-1] == ("refused", "google", "not_on_list", "stranger-9@example.com")


def test_text_from_outside_is_cut_and_cannot_control_a_terminal(db, visitor):
    access_log.record(access_log.REFUSED, method="google", email="\x1b[2Jevil\n" + "x" * 400, reason="not_on_list")
    (row,) = rows(db, visitor)
    assert row.email.startswith("[2Jevilxxx") and len(row.email) == 255


def test_the_command_lists_who_got_in_and_who_did_not(client, staff, monkeypatch):
    stranger = f"stranger-{uuid4()}@example.com"
    _google_sign_in(client, _claims(staff), monkeypatch)
    client.post("/sign-out")
    for _ in range(2):
        _google_sign_in(client, _claims(stranger), monkeypatch)

    def listed(*options):
        out = CliRunner().invoke(cli, ["admin-access-log", *options])
        assert out.exit_code == 0, out.output
        return out.output.splitlines()

    lines = listed()
    (refused,) = [line for line in lines if stranger in line]
    assert "refused with google: not on the staff list (2 times since" in refused
    out, signed_in = [line for line in lines if staff in line]
    assert "signed out" in out and "signed in with google" in signed_in, "newest first"
    assert not any(staff in line for line in listed("--refused"))
    assert len(listed("--email", staff.upper())) == 3


def test_the_table_belongs_to_no_organisation():
    assert not issubclass(AdminAccessEvent, TenantScoped)
    assert "org_id" not in AdminAccessEvent.__table__.columns
