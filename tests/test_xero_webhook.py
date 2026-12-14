"""Xero webhook ingress with browser CSRF enabled and a real PostgreSQL queue."""

import base64
import hashlib
import hmac
import json
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

from app.features.crm.models.xero_tenant import XeroTenant
from app.features.xero_sync import webhook
from app.features.xero_sync.models.sync_request import XeroSyncRequest
from tests.factories import OrganisationFactory
from tests.org_purge import purge_orgs

URL = "https://localhost/webhooks/xero"


@pytest.fixture
def receiver(monkeypatch):
    from app.api.app_factory import create_app

    key = str(uuid4())
    monkeypatch.setenv("XERO_WEBHOOK_KEY_TEST", key)
    monkeypatch.delenv("BIZE_XERO_SYNC_ENABLED", raising=False)
    app = create_app()
    app.config["WTF_CSRF_ENABLED"] = True
    client = app.test_client()

    def deliver(events, *, signing_key=key, extra=b""):
        raw = json.dumps({"events": events, "entropy": "test"}, indent=2).encode()
        signature = base64.b64encode(hmac.new(signing_key.encode(), raw, hashlib.sha256).digest()).decode()
        return client.post(
            URL, data=raw + extra, content_type="application/json", headers={"X-Xero-Signature": signature}
        )

    return client, deliver


def _event(tenant, category="INVOICE", **fields):
    return {
        "eventCategory": category,
        "tenantId": tenant,
        "tenantType": "ORGANISATION",
        "eventType": "UPDATE",
        **fields,
    }


@pytest.fixture
def links(db):
    entries = [
        XeroTenant(org_id=OrganisationFactory().id, xero_tenant_id=str(uuid4()), is_connected=i != 2) for i in range(4)
    ]
    db.add_all(entries)
    db.commit()
    pairs = [(e.org_id, e.xero_tenant_id) for e in entries]
    yield pairs
    db.rollback()
    purge_orgs(db, [org for org, _ in pairs])
    db.commit()


def _queued(db, links):
    db.expire_all()
    rows = db.query(XeroSyncRequest).filter(XeroSyncRequest.org_id.in_([org for org, _ in links])).all()
    assert all(r.triggered_by == "webhook" and r.kind == "incremental" and r.requested_by is None for r in rows)
    return rows


def test_intent_handshake_no_session_or_browser_csrf(receiver):
    client, deliver = receiver
    response = deliver([])
    assert response.status_code == 200 and not response.data
    assert "Set-Cookie" not in response.headers
    assert deliver([], extra=b" ").status_code == 401
    assert deliver([], signing_key="wrong").status_code == 401
    assert client.post(URL, data=b"not JSON").status_code == 401
    assert client.post(URL, data=b"x" * (webhook.MAX_BYTES + 1)).status_code == 413
    assert deliver(None).status_code == 400


def test_missing_key_never_uses_production_key_or_client_secret(receiver, monkeypatch):
    _, deliver = receiver
    monkeypatch.delenv("XERO_WEBHOOK_KEY_TEST")
    monkeypatch.setenv("XERO_WEBHOOK_KEY", "wrong")
    monkeypatch.setenv("XERO_CLIENT_SECRET_TEST", "wrong")
    assert deliver([], signing_key="wrong").status_code == 404


@pytest.mark.parametrize("category", ["CONTACT", "INVOICE", "CREDITNOTE"])
def test_routes_only_signed_connected_tenants_and_coalesces(receiver, db, links, category):
    client, deliver = receiver
    (a, ta), (b, tb), (_, disconnected), (unrelated, other) = links
    with client.session_transaction() as session:
        session["org_id"] = str(unrelated)
        session["user_id"] = str(uuid4())
    events = [
        _event(ta.upper(), category, org_id=str(unrelated), eventType="CREATE"),
        _event(ta, category),
        _event(tb, category),
        _event(disconnected),
        _event(str(uuid4())),
        _event(other, "PAYMENT"),
        _event(other, tenantType="APPLICATION"),
    ]
    assert deliver(events, signing_key="wrong").status_code == 401
    assert not _queued(db, links)
    assert deliver(events).status_code == 200
    assert deliver([_event(ta, category)]).status_code == 200
    rows = _queued(db, links)
    assert len(rows) == 2 and {r.org_id for r in rows} == {a, b}
    for row in rows:
        row.status = "done"
    db.commit()
    assert deliver(events).status_code == 200
    assert len(_queued(db, links)) == 2


def test_kill_switch_and_rollback_leave_no_lost_retries(receiver, db, links, monkeypatch):
    _, deliver = receiver
    events = [_event(links[0][1]), _event(links[1][1])]
    monkeypatch.setenv("BIZE_XERO_SYNC_ENABLED", "0")
    assert deliver(events).status_code == 200
    assert not _queued(db, links)
    monkeypatch.delenv("BIZE_XERO_SYNC_ENABLED")
    enqueue = webhook.enqueue_sync
    calls = []

    def fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise OperationalError(None, None, RuntimeError("test"))
        return enqueue(*args, **kwargs)

    monkeypatch.setattr(webhook, "enqueue_sync", fail_second)
    assert deliver(events).status_code == 503
    assert not _queued(db, links)
    assert deliver(events).status_code == 200
    assert len(_queued(db, links)) == 2
