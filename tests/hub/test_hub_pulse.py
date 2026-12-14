"""Pulse carries only refresh hints to the live Hub member's own stream."""

import secrets
from uuid import UUID

import pytest

from app.core.realtime import user_topic
from app.features.hub.models import HubMember
from app.features.hub.services import topics
from tests.hub.test_hub_messages import _start
from tests.test_realtime import listener as _listener

listener = _listener


@pytest.fixture(autouse=True)
def _pulse(monkeypatch):
    monkeypatch.setenv("PULSE_ENABLED", "1")
    monkeypatch.setenv("PULSE_PUBLIC_URL", "https://rt.example.test")
    monkeypatch.setenv("PULSE_TICKET_SECRET", secrets.token_hex(32))


def test_member_ticket_is_scoped_and_does_not_provision_hub_membership(hub):
    client, other = hub.login("a_staff"), hub.login("b_staff")
    user = hub.users["a_staff"]
    path = "/api/realtime/ticket"
    assert client.post(path).get_json()["enabled"]
    assert hub.db.query(HubMember).filter_by(user_id=user.id).first() is None
    topic = user_topic(hub.member(client)["id"])
    assert topic in client.post(path).get_json()["topics"]
    assert other.post(path, json={"topics": [topic]}).status_code == 403
    assert topics.hub_topics(user, hub.orgs["b"].id) == []
    hub.entitle("a", False)
    assert topic not in client.post(path).get_json()["topics"]


def test_dm_notification_and_ack_hints_honour_prefs_blocks_and_commit(hub, listener):
    sender, recipient = hub.login("a_staff"), hub.login("b_staff")
    member_id = hub.member(recipient)["id"]
    topic = user_topic(member_id)
    conv = _start(sender, member_id)
    path = f"/api/hub/conversations/{conv}"
    message = {"topic": topic, "kind": "hub.message", "ids": []}
    notification = {"topic": topic, "kind": "hub.notification", "ids": []}

    def hints():
        return [h for h in listener(0.15) if h["kind"].startswith("hub.")]

    topics.hint(hub.db, UUID(member_id), "hub.message")
    hub.db.rollback()
    assert hints() == []
    sent = sender.post(path + "/messages", json={"body": "Private text"})
    assert sent.status_code == 201
    assert hints() == [notification, message]
    assert recipient.put(path + "/read", json={"message_id": sent.get_json()["id"]}).status_code == 200
    assert hints() == [message]
    assert recipient.post("/api/hub/notifications/read").status_code == 200
    assert hints() == [notification]

    assert recipient.put("/api/hub/me/notification-preferences", json={"prefs": {"dm": False}}).status_code == 200
    assert sender.post(path + "/messages", json={"body": "Second"}).status_code == 201
    assert hints() == [message]
    assert sender.put(f"/api/hub/blocks/{member_id}").status_code == 200
    assert sender.post(path + "/messages", json={"body": "Blocked"}).status_code == 403
    assert hints() == []


def test_publish_failure_preserves_the_message_and_poll(hub, monkeypatch):
    from sqlalchemy import text

    sender, recipient = hub.login("a_staff"), hub.login("b_staff")
    conv = _start(sender, hub.member(recipient)["id"])
    cursor = recipient.get("/api/hub/updates").get_json()["cursor"]

    def unavailable(*args, session, **kwargs):
        session.execute(text("SELECT 1/0"))

    monkeypatch.setattr(topics, "publish", unavailable)
    sent = sender.post(f"/api/hub/conversations/{conv}/messages", json={"body": "Still delivered"})
    assert sent.status_code == 201
    data = recipient.get("/api/hub/updates", query_string={"since": cursor}).get_json()
    assert data["unread"] == {"messages": 1, "notifications": 1}
    assert [row["body"] for row in data["messages"]] == ["Still delivered"]
