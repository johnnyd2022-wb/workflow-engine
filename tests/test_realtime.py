"""Real time through Pulse, the Flask side (spec .agents/specs/pulse.md, AC15-AC21, AC24, AC27)."""

from __future__ import annotations

import json
import secrets
import select
import time
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.core.db import engine
from app.core.db.models.organisation import Organisation
from app.core.db.repositories.user_repo import UserRepository
from app.core.realtime import CHANNEL, build_payload, publish, register_topic_provider, unregister_topic_provider
from app.core.realtime.tickets import mint_ticket, read_ticket
from app.core.security import csp
from app.core.security.auth_service import AuthService
from tests.factories import OrganisationFactory

PASSWORD = "TestPass123!"
SECRET = secrets.token_hex(32)  # per run: no fixed key in the repo
PULSE_URL = "https://rt.example.test"


@pytest.fixture
def realtime_on(monkeypatch):
    # These tests pin core's grant (own topic, then what the test registers). Features register their own
    # providers at app start (CRM's org:<id>:xero, spec xero_sync AC11; tested in test_xero_sync_worker.py),
    # so start each test from an empty provider list.
    import app.core.realtime as realtime_package
    from app.core.realtime import topics as topics_module

    monkeypatch.setattr(topics_module, "_providers", [])
    # An app created during the test (whichever fixture runs first) must not add them back.
    monkeypatch.setattr(realtime_package, "register_topic_provider", lambda provider: None)
    monkeypatch.setenv("PULSE_ENABLED", "1")
    monkeypatch.setenv("PULSE_PUBLIC_URL", PULSE_URL)
    monkeypatch.setenv("PULSE_TICKET_SECRET", SECRET)


@pytest.fixture
def listener():
    """A raw LISTEN connection, outside SQLAlchemy's transaction handling."""
    raw = engine.raw_connection()
    conn = raw.driver_connection
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(f"LISTEN {CHANNEL}")

    def drain(timeout: float = 0.5) -> list[dict]:
        deadline = time.monotonic() + timeout
        out = []
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if select.select([conn], [], [], remaining) == ([], [], []):
                break
            conn.poll()
            while conn.notifies:
                note = conn.notifies.pop(0)
                if note.channel == CHANNEL:
                    out.append(json.loads(note.payload))
        return out

    yield drain
    with conn.cursor() as cur:
        cur.execute("UNLISTEN *")
    # Never hand a pooled connection back in autocommit: later sessions' SAVEPOINTs need a transaction.
    raw.invalidate()


@pytest.fixture
def orgs(db):
    """Two orgs, one signed-in client each."""
    from app.api.app_factory import create_app

    flask_app = create_app()
    flask_app.config["TESTING"] = True
    flask_app.config["WTF_CSRF_ENABLED"] = False
    made = []
    for _ in range(2):
        org = OrganisationFactory()
        db.commit()
        email = f"rt_{uuid4()}@test.com"
        user = UserRepository(db).create_user(
            org_id=org.id, email=email, password_hash=AuthService.hash_password(PASSWORD), is_active=True
        )
        db.commit()
        client = flask_app.test_client()
        client.environ_base["wsgi.url_scheme"] = "https"
        client.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
        r = client.post("/auth/login", json={"email": email, "password": PASSWORD})
        assert r.status_code in (200, 201), r.data
        made.append({"org_id": org.id, "user_id": user.id, "client": client, "app": flask_app})
    with flask_app.app_context():
        yield made
    db.rollback()
    ids = [m["org_id"] for m in made]
    db.query(Organisation).filter(Organisation.id.in_(ids)).delete(synchronize_session=False)
    db.commit()


# --- publish() ---------------------------------------------------------------------------


def test_publish_is_delivered_only_after_commit(db, listener):
    """AC15: a rolled-back publish sends nothing; a committed one sends exactly its hint."""
    topic = f"org:{uuid4()}:demo"
    publish(topic, "demo.rolled_back", ["a"], 1, session=db)
    db.rollback()
    assert listener() == []

    publish(topic, "demo.changed", [uuid4().hex, 7], cursor="c-9", session=db)
    assert listener(0.2) == [], "nothing may arrive before the commit"
    db.commit()
    got = listener()
    assert len(got) == 1
    assert got[0]["topic"] == topic and got[0]["kind"] == "demo.changed" and got[0]["cursor"] == "c-9"
    assert set(got[0]) == {"topic", "kind", "ids", "cursor"}


def test_payload_holds_only_hint_keys():
    """AC27: the payload has exactly topic, kind, ids and (when given) cursor."""
    assert set(json.loads(build_payload("user:abc", "hub.message", ["1"], 5))) == {"topic", "kind", "ids", "cursor"}
    assert json.loads(build_payload("user:abc", "hub.message")) == {
        "topic": "user:abc",
        "kind": "hub.message",
        "ids": [],
    }


@pytest.mark.parametrize(
    ("topic", "kind", "ids", "cursor"),
    [
        ("user", "k", [], None),  # no segment
        ("User:abc", "k", [], None),
        ("user:a b", "k", [], None),
        ("user:abc", "Hub Message", [], None),
        ("user:abc", "k", "abc", None),  # a string is not a list of ids
        ("user:abc", "k", ["hello world"], None),  # an id can't carry text
        ("user:abc", "k", [{"body": "x"}], None),
        ("user:abc", "k", [True], None),
        ("user:abc", "k", [str(i) for i in range(51)], None),
        ("user:abc", "k", [], "has space"),
        ("user:abc", "k", [], 1.5),
    ],
)
def test_publish_refuses_what_breaks_the_wire_rules(topic, kind, ids, cursor):
    """AC16: only well-formed hints; nowhere to put a body."""
    with pytest.raises(ValueError):
        build_payload(topic, kind, ids, cursor)


def test_publish_takes_no_extra_fields():
    """AC16/AC27: there is no parameter a message body could go in."""
    with pytest.raises(TypeError):
        publish("user:abc", "hub.message", body="hello")  # type: ignore[call-arg]


# --- tickets -----------------------------------------------------------------------------


def test_ticket_endpoint_issues_a_scoped_ticket(orgs, realtime_on):
    """AC17: the ticket verifies, names the caller and their org, and grants their own topic."""
    me = orgs[0]
    r = me["client"].post("/api/realtime/ticket")
    assert r.status_code == 200, r.data
    body = r.get_json()
    assert body["enabled"] is True and body["url"] == PULSE_URL
    assert body["topics"] == [f"user:{me['user_id']}"]
    assert r.headers["Cache-Control"] == "no-store"
    claims = read_ticket(SECRET.encode(), body["ticket"])
    assert claims["sub"] == str(me["user_id"]) and claims["org"] == str(me["org_id"])
    assert claims["aud"] == "pulse" and claims["v"] == 1
    assert claims["exp"] - claims["iat"] == 60 and body["expires_at"] == claims["exp"]
    assert len(claims["jti"]) == 32
    with pytest.raises(ValueError):
        read_ticket(b"another-secret-that-is-also-32-bytes!!", body["ticket"])


def test_ticket_tickets_are_unique(orgs, realtime_on):
    a = orgs[0]["client"].post("/api/realtime/ticket").get_json()["ticket"]
    b = orgs[0]["client"].post("/api/realtime/ticket").get_json()["ticket"]
    assert a != b


def test_ticket_refuses_topics_outside_the_grant(orgs, realtime_on):
    """AC17: asking for another person's topic is 403."""
    me, other = orgs
    r = me["client"].post("/api/realtime/ticket", json={"topics": [f"user:{other['user_id']}"]})
    assert r.status_code == 403 and r.get_json() == {"error": "topic_not_granted"}
    ok = me["client"].post("/api/realtime/ticket", json={"topics": [f"user:{me['user_id']}"]})
    assert ok.status_code == 200


def test_ticket_body_is_validated(orgs, realtime_on):
    client = orgs[0]["client"]
    assert client.post("/api/realtime/ticket", json={"topics": [], "x": 1}).status_code == 400
    assert client.post("/api/realtime/ticket", json={"topics": "user:x"}).status_code == 400
    assert client.post("/api/realtime/ticket", json={"topics": ["user:x"] * 33}).status_code == 400


def test_ticket_needs_a_session(orgs, realtime_on):
    """AC17: signed out is 401 (a contract-manufacturing portal principal has no staff session either)."""
    anon = orgs[0]["app"].test_client()
    anon.environ_base["wsgi.url_scheme"] = "https"
    anon.environ_base["HTTP_X_FORWARDED_PROTO"] = "https"
    assert anon.post("/api/realtime/ticket").status_code == 401
    assert anon.post("/api/realtime/ping").status_code == 401


@pytest.mark.parametrize(
    "env",
    [
        {"PULSE_ENABLED": "0"},
        {"PULSE_TICKET_SECRET": ""},
        {"PULSE_TICKET_SECRET": "too-short"},
        {"PULSE_PUBLIC_URL": ""},
        {"PULSE_PUBLIC_URL": "not a url"},
    ],
)
def test_ticket_says_disabled_when_real_time_is_off(orgs, realtime_on, monkeypatch, env, listener):
    """AC18: the kill switch, or a missing secret or URL, turns real time off (200, not a 5xx)."""
    monkeypatch.setattr("app.core.realtime.settings.config.get", lambda *a, **k: "")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    r = orgs[0]["client"].post("/api/realtime/ticket")
    assert r.status_code == 200 and r.get_json() == {"enabled": False}
    ping = orgs[0]["client"].post("/api/realtime/ping")
    assert ping.status_code == 200 and ping.get_json() == {"enabled": False, "sent": False}
    assert listener() == [], "a switched-off ping publishes nothing"


def test_org_topics_are_granted_per_tenant(orgs, realtime_on):
    """AC24 (Flask half): a provider's org topic goes to that org's users only."""

    def demo(user, org_id):
        return [f"org:{org_id}:demo"]

    def broken(user, org_id):
        raise RuntimeError("a broken feature")

    def malformed(user, org_id):
        return ["NOT A TOPIC"]

    a, b = orgs
    for provider in (demo, broken, malformed):
        register_topic_provider(provider)
    try:
        body = a["client"].post("/api/realtime/ticket").get_json()
        assert body["topics"] == [f"user:{a['user_id']}", f"org:{a['org_id']}:demo"]
        r = a["client"].post("/api/realtime/ticket", json={"topics": [f"org:{b['org_id']}:demo"]})
        assert r.status_code == 403
        r = b["client"].post("/api/realtime/ticket", json={"topics": [f"org:{b['org_id']}:demo"]})
        assert r.status_code == 200
        assert read_ticket(SECRET.encode(), r.get_json()["ticket"])["topics"] == [f"org:{b['org_id']}:demo"]
    finally:
        for provider in (demo, broken, malformed):
            unregister_topic_provider(provider)


def test_ping_publishes_to_your_own_topic_only(orgs, realtime_on, listener):
    """AC19."""
    me = orgs[0]
    r = me["client"].post("/api/realtime/ping")
    assert r.status_code == 200
    got = listener()
    assert [(e["topic"], e["kind"], e["ids"]) for e in got] == [(f"user:{me['user_id']}", "pulse.ping", [])]
    assert got[0]["cursor"] == r.get_json()["cursor"]


def test_mint_refuses_a_short_secret():
    with pytest.raises(ValueError):
        mint_ticket(b"short", user_id=uuid4(), org_id=uuid4(), topics=["user:x"])


# --- CSP -----------------------------------------------------------------------------------


def _connect_src(policy: str) -> str:
    return next(d for d in policy.split("; ") if d.startswith("connect-src"))


def test_csp_allows_pulse_only_when_configured(orgs, realtime_on, monkeypatch):
    """AC20."""
    client = orgs[0]["client"]
    on = client.get("/core/settings")
    assert PULSE_URL in _connect_src(on.headers["Content-Security-Policy"])
    assert PULSE_URL in _connect_src(on.headers["Content-Security-Policy-Report-Only"])
    monkeypatch.setenv("PULSE_ENABLED", "0")
    off = client.get("/core/settings")
    assert _connect_src(off.headers["Content-Security-Policy"]) == _connect_src(csp.enforced_policy("n"))
    assert "rt.example.test" not in off.headers["Content-Security-Policy"]


def test_connect_src_is_only_the_origin(realtime_on, monkeypatch):
    monkeypatch.setenv("PULSE_PUBLIC_URL", "https://rt.example.test:8443/some/path")
    from app.core.realtime.settings import realtime_settings

    assert realtime_settings().origin == "https://rt.example.test:8443"


def test_pg_notify_is_the_only_sql(db):
    """publish() is one statement in the caller's transaction, nothing else."""
    statements = []
    from sqlalchemy import event

    def capture(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        publish("user:abc", "demo.x", session=db)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
        db.rollback()
    assert [s for s in statements if "pg_notify" in s] == statements[-1:]
    assert db.execute(text("SELECT 1")).scalar() == 1


# --- review of MR !778: ticket size, malformed config, reaching open streams --------------------


# The longest topic the wire rules allow: a 32-character name and four 64-character parts.
def _long_topic(org_id, n: int) -> str:
    return f"org:{org_id}:{n:064d}:{'x' * 64}:{'y' * 64}"


def test_ticket_size_cap_matches_pulse():
    """Pulse refuses a ticket over 4096 bytes (services/pulse/internal/auth/ticket.go MaxTicketBytes)."""
    from app.core.realtime.tickets import MAX_TICKET_BYTES

    assert MAX_TICKET_BYTES == 4096


def test_mint_refuses_a_ticket_pulse_would_reject():
    """At the boundary: the largest ticket within the cap is minted; one byte-group more is refused."""
    from app.core.realtime.tickets import MAX_TICKET_BYTES, TicketTooLargeError

    user_id, org_id = uuid4(), uuid4()
    topics = [f"user:{user_id}"]
    while True:
        try:
            ticket, _ = mint_ticket(SECRET.encode(), user_id=user_id, org_id=org_id, topics=topics + ["pad:x"])
        except TicketTooLargeError:
            break
        assert len(ticket) <= MAX_TICKET_BYTES
        topics.append(_long_topic(org_id, len(topics)))
    topics.pop()  # the last one that fitted with a 1-character pad
    largest = None
    for pad in range(1, 257):
        part = "pad" + "".join(f":{'p' * min(64, pad - i)}" for i in range(0, pad, 64))
        try:
            ticket, _ = mint_ticket(SECRET.encode(), user_id=user_id, org_id=org_id, topics=topics + [part])
        except TicketTooLargeError:
            break
        largest = ticket
    else:
        pytest.fail("never reached the cap")
    assert largest is not None and MAX_TICKET_BYTES - 4 <= len(largest) <= MAX_TICKET_BYTES


def test_ticket_endpoint_never_issues_a_ticket_pulse_would_reject(orgs, realtime_on):
    """16+ long topics would sign to ~6 KB. The default grant is trimmed to fit, own topic first,
    and says so; asking explicitly for a set that can't fit is a clear 413."""
    from app.core.realtime.tickets import MAX_TICKET_BYTES

    me = orgs[0]
    many = [_long_topic(me["org_id"], n) for n in range(30)]

    def lots(user, org_id):
        return many

    register_topic_provider(lots)
    try:
        r = me["client"].post("/api/realtime/ticket")
        assert r.status_code == 200, r.data
        body = r.get_json()
        assert body["enabled"] is True and body["truncated"] is True
        assert len(body["ticket"]) <= MAX_TICKET_BYTES
        assert body["topics"][0] == f"user:{me['user_id']}"
        assert body["topics"][1:] == many[: len(body["topics"]) - 1]
        assert read_ticket(SECRET.encode(), body["ticket"])["topics"] == body["topics"]

        r = me["client"].post("/api/realtime/ticket", json={"topics": many})
        assert r.status_code == 413 and r.get_json() == {"error": "ticket_too_large"}

        small = me["client"].post("/api/realtime/ticket", json={"topics": many[:2]}).get_json()
        assert small["topics"] == many[:2] and "truncated" not in small
    finally:
        unregister_topic_provider(lots)


@pytest.mark.parametrize(
    "url",
    [
        "https://[::1",  # an unmatched IPv6 bracket: urlsplit raises
        "https://user:pw@rt.example.test",  # userinfo must never reach the CSP
        "https://user@rt.example.test",
        "https://rt.example.test:99999",  # a port urlsplit can't read
        "https://",
        "https://rt example.test",
    ],
)
def test_malformed_pulse_url_turns_real_time_off_and_pages_still_render(orgs, realtime_on, monkeypatch, url):
    """A bad PULSE_PUBLIC_URL disables real time with a warning; it never raises from the CSP hook."""
    from app.core.realtime import settings as rt_settings

    warnings = []
    monkeypatch.setattr(rt_settings.logger, "warning", lambda event, **kw: warnings.append(event))
    monkeypatch.setenv("PULSE_PUBLIC_URL", url)
    got = rt_settings.realtime_settings()
    assert got.enabled is False and got.origin is None
    assert "realtime_public_url_invalid" in warnings
    page = orgs[0]["client"].get("/core/settings")
    assert page.status_code == 200
    policy = page.headers["Content-Security-Policy"]
    assert _connect_src(policy) == _connect_src(csp.enforced_policy("n"))
    assert "pw@" not in policy and "user@" not in policy
    assert orgs[0]["client"].post("/api/realtime/ticket").get_json() == {"enabled": False}


def test_csp_hook_survives_a_settings_failure(monkeypatch):
    """Whatever goes wrong reading real-time settings, CSP falls back to no Pulse origin."""

    def boom():
        raise RuntimeError("settings broke")

    monkeypatch.setattr("app.core.realtime.settings.realtime_settings", boom)
    assert csp.realtime_connect_sources() == ()


@pytest.fixture
def control_listener():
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


def test_disconnect_streams_sends_a_control_on_commit(db, control_listener):
    """The kill switch reaching open streams: Pulse ends matching streams on this NOTIFY
    (services/pulse/internal/bus/control.go), and their re-ticket then goes through Flask."""
    from app.core.realtime.control import CONTROL_CHANNEL, disconnect_streams

    assert CONTROL_CHANNEL == "pulse_control"
    user_id, org_id = uuid4(), uuid4()
    disconnect_streams(user_id=user_id, session=db)
    db.rollback()
    assert control_listener() == [], "a rolled-back disconnect sends nothing"
    disconnect_streams(user_id=user_id, session=db)
    disconnect_streams(org_id=org_id, session=db)
    disconnect_streams(session=db)
    db.commit()
    assert control_listener() == [
        {"action": "disconnect", "user": str(user_id)},
        {"action": "disconnect", "org": str(org_id)},
        {"action": "disconnect"},
    ]


def test_disconnect_cli_sends_the_control(control_listener):
    from click.testing import CliRunner

    from app.cli.pulse import pulse

    org_id = uuid4()
    result = CliRunner().invoke(pulse, ["disconnect", "--org", str(org_id)])
    assert result.exit_code == 0, result.output
    assert control_listener() == [{"action": "disconnect", "org": str(org_id)}]
    bad = CliRunner().invoke(pulse, ["disconnect", "--user", "not-a-uuid"])
    assert bad.exit_code != 0
