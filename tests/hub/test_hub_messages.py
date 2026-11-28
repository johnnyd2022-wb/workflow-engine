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
