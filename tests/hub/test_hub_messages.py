"""HUB-DM: one-to-one messages, participants only (spec AC18-AC20)."""

from __future__ import annotations


def _start(c, member_id):
    resp = c.post("/api/hub/conversations", json={"member_id": member_id})
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()["id"]


def test_ac18_participants_only(hub, platform_admin):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    b_member = hub.member(b)
    conv = _start(a, b_member["id"])
    assert _start(b, hub.member(a)["id"]) == conv  # one conversation per pair
    assert a.post(f"/api/hub/conversations/{conv}/messages", json={"body": "Kia ora"}).status_code == 201
    b.post(f"/api/hub/conversations/{conv}/messages", json={"body": "Hi!"})
    msgs = b.get(f"/api/hub/conversations/{conv}").get_json()["messages"]
    assert [m["body"] for m in msgs] == ["Kia ora", "Hi!"]
    for outsider in (hub.login("a_admin"), hub.login(hub.add_user("b")), hub.login(platform_admin)):
        assert outsider.get(f"/api/hub/conversations/{conv}").status_code == 404
        assert outsider.post(f"/api/hub/conversations/{conv}/messages", json={"body": "x"}).status_code == 404
        assert conv not in {c["id"] for c in outsider.get("/api/hub/conversations").get_json()["conversations"]}
    assert a.post("/api/hub/conversations", json={"member_id": hub.member(a)["id"]}).status_code == 403


def test_ac19_blocks_stop_messages_and_hide_conversation(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    b_member = hub.member(b)
    conv = _start(a, b_member["id"])
    a.post(f"/api/hub/conversations/{conv}/messages", json={"body": "hello"})
    b.put(f"/api/hub/blocks/{hub.member(a)['id']}")
    assert a.post(f"/api/hub/conversations/{conv}/messages", json={"body": "again"}).status_code == 403
    assert b.post(f"/api/hub/conversations/{conv}/messages", json={"body": "x"}).status_code == 403
    assert a.post("/api/hub/conversations", json={"member_id": b_member["id"]}).status_code == 403
    assert conv not in {c["id"] for c in b.get("/api/hub/conversations").get_json()["conversations"]}


def test_ac19_inactive_recipient_refused(hub):
    a = hub.login("a_staff")
    leaver = hub.add_user("b")
    leaver_member = hub.member(hub.login(leaver))
    leaver.is_active = False
    hub.db.commit()
    assert a.post("/api/hub/conversations", json={"member_id": leaver_member["id"]}).status_code == 403


def test_ac20_inbox_unread_and_read(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    conv = _start(a, hub.member(b)["id"])
    for body in ("one", "two"):
        a.post(f"/api/hub/conversations/{conv}/messages", json={"body": body})
    inbox = b.get("/api/hub/conversations").get_json()["conversations"]
    row = [c for c in inbox if c["id"] == conv][0]
    assert row["unread"] == 2 and row["last_message"] == "two"
    assert b.get("/api/hub/unread").get_json()["messages"] == 2
    b.get(f"/api/hub/conversations/{conv}")
    assert [c for c in b.get("/api/hub/conversations").get_json()["conversations"] if c["id"] == conv][0]["unread"] == 0


def test_ac20_long_history_and_older_pages_preserve_new_unread_messages(hub):
    from datetime import timedelta
    from uuid import UUID

    from app.core.utils.time import utc_now
    from app.features.hub.models import HubMessage

    sender, recipient = hub.login("a_staff"), hub.login("b_staff")
    conversation_id = _start(sender, hub.member(recipient)["id"])
    url = f"/api/hub/conversations/{conversation_id}"
    start = utc_now() - timedelta(minutes=20)
    sender_id = UUID(hub.member(sender)["id"])
    hub.db.add_all(
        HubMessage(
            org_id=hub.orgs["a"].id,
            conversation_id=UUID(conversation_id),
            sender_id=sender_id,
            body=f"Message {i}",
            created_at=start + timedelta(seconds=i // 2),
        )
        for i in range(503)
    )
    hub.db.commit()
    page = recipient.get(url).get_json()
    bodies = {m["body"] for m in page["messages"]}
    assert "Message 502" in bodies and "Message 0" not in bodies
    assert page["next_cursor"]
    assert sender.post(f"{url}/messages", json={"body": "Arrived after first page"}).status_code == 201
    while page["next_cursor"]:
        page = recipient.get(url, query_string={"after": page["next_cursor"]}).get_json()
        chunk = {m["body"] for m in page["messages"]}
        assert not bodies.intersection(chunk)
        bodies.update(chunk)
    assert bodies == {f"Message {i}" for i in range(503)}
    assert recipient.get("/api/hub/unread").get_json()["messages"] == 1


def test_ac44_global_updates_respect_participation_switches_blocks_and_display_ack(hub):
    sender, recipient = hub.login("a_staff"), hub.login("b_staff")
    member_id = hub.member(recipient)["id"]
    conv = _start(sender, member_id)
    second_sender = hub.login("b_admin")
    second_conv = _start(second_sender, member_id)
    other = hub.login("a_admin")
    hidden_conv = _start(sender, hub.member(other)["id"])
    url = f"/api/hub/conversations/{conv}"
    poll_url = "/api/hub/updates"
    initial = recipient.get(poll_url)
    assert initial.status_code == 200
    cursor = initial.get_json()["cursor"]
    unchanged = recipient.get(poll_url, query_string={"since": cursor})
    assert unchanged.status_code == 200
    assert unchanged.get_json() == {**initial.get_json(), "messages": [], "has_more": False}

    first = sender.post(f"{url}/messages", json={"body": "First update"}).get_json()
    second = second_sender.post(
        f"/api/hub/conversations/{second_conv}/messages", json={"body": "Another conversation"}
    ).get_json()
    sender.post(f"/api/hub/conversations/{hidden_conv}/messages", json={"body": "Not for the viewer"})
    response = recipient.get(poll_url, query_string={"since": cursor})
    data = response.get_json()
    assert [(m["conversation_id"], m["id"]) for m in data["messages"]] == [
        (conv, first["id"]),
        (second_conv, second["id"]),
    ]
    assert data["unread"] == {"messages": 2, "notifications": 2}
    assert other.put(f"{url}/read", json={"message_id": first["id"]}).status_code == 404
    assert recipient.put(f"{url}/read", json={"message_id": second["id"]}).status_code == 404
    assert recipient.put(f"{url}/read", json={"message_id": first["id"]}).status_code == 200
    acked = recipient.get(poll_url, query_string={"since": data["cursor"]}).get_json()
    assert acked["messages"] == [] and acked["unread"]["messages"] == 1

    hub.switch("a", "dms", False)
    filtered = recipient.get(poll_url, query_string={"since": cursor}).get_json()
    assert [m["id"] for m in filtered["messages"]] == [second["id"]]
    assert filtered["unread"] == {"messages": 1, "notifications": 1}
    hub.switch("a", "dms", None)
    sender.put(f"/api/hub/blocks/{member_id}")
    filtered = recipient.get(poll_url, query_string={"since": cursor}).get_json()
    assert [m["id"] for m in filtered["messages"]] == [second["id"]]
    assert filtered["unread"] == {"messages": 1, "notifications": 1}


def test_ac44_global_updates_use_one_query_regardless_of_conversation_count(hub):
    from sqlalchemy import event

    from app.features.hub.services.membership import resolve_viewer
    from app.features.hub.services.updates import poll

    recipient = hub.login("b_staff")
    member_id = hub.member(recipient)["id"]

    def query_count():
        viewer = resolve_viewer(hub.db, hub.users["b_staff"])
        engine = hub.db.get_bind()
        queries = []

        def count(_conn, _cursor, statement, *_args):
            queries.append(statement)

        event.listen(engine, "before_cursor_execute", count)
        try:
            result = poll(hub.db, viewer, since=None)
        finally:
            event.remove(engine, "before_cursor_execute", count)
        return len(queries), result["unread"]["messages"]

    assert query_count() == (1, 0)
    for who in ("a_admin", "a_staff", "a_sales", "b_admin"):
        sender = hub.login(who)
        conv = _start(sender, member_id)
        assert sender.post(f"/api/hub/conversations/{conv}/messages", json={"body": "New"}).status_code == 201
    assert query_count() == (1, 4)
