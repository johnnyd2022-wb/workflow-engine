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
