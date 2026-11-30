"""HUB-SAFETY: preferences, blocks, reports, moderation (spec AC28-AC31, A19)."""

from __future__ import annotations

import pytest


def _post(c, body="hello"):
    return c.post("/api/hub/posts", json={"kind": "update", "body": body}).get_json()


def test_ac28_preferences_stop_a_kind_and_lists_are_private(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    post = _post(a)
    assert a.put("/api/hub/me/notification-preferences", json={"prefs": {"comment": False}}).status_code == 200
    b.post(f"/api/hub/posts/{post['id']}/comments", json={"body": "hi"})
    b.post(f"/api/hub/posts/{post['id']}/reactions", json={"kind": "celebrate"})
    kinds = [n["kind"] for n in a.get("/api/hub/notifications").get_json()["notifications"]]
    assert "comment" not in kinds and "reaction" in kinds
    assert b.get("/api/hub/notifications").get_json()["notifications"] == []
    note_id = a.get("/api/hub/notifications").get_json()["notifications"][0]["id"]
    b.post(f"/api/hub/notifications/{note_id}/read")
    assert a.get("/api/hub/unread").get_json()["notifications"] == 1
    assert a.post("/api/hub/notifications/read").get_json()["notifications"] == 0
    assert a.put("/api/hub/me/notification-preferences", json={"prefs": {"spam": False}}).status_code == 400


def test_ac29_cannot_block_self_and_blocked_actions_never_notify(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    a_member = hub.member(a)
    assert a.put(f"/api/hub/blocks/{a_member['id']}").status_code == 400
    post = _post(a)
    a.put(f"/api/hub/blocks/{hub.member(b)['id']}")
    # B can't see A's post any more, so B can't comment or react either.
    assert b.post(f"/api/hub/posts/{post['id']}/comments", json={"body": "x"}).status_code == 404
    assert b.post(f"/api/hub/posts/{post['id']}/reactions", json={"kind": "like"}).status_code == 404
    # (that the notify path itself honours blocks is proven in test_hub_audit_fixes.py::test_f4_*)
    assert hub.member(b)["id"] not in {m["id"] for m in a.get("/api/hub/members").get_json()["members"]}
    assert b.get(f"/api/hub/members/{a_member['id']}").status_code == 404
    assert [x["name"] for x in a.get("/api/hub/blocks").get_json()["blocked"]] == ["Ben"]


@pytest.mark.parametrize("target", ["post", "comment", "message", "offer", "event", "member"])
def test_ac30_reports_reach_the_queue_only_for_admins(hub, platform_admin, target):
    from tests.hub.conftest import offer_payload

    a, b = hub.login("a_staff"), hub.login("b_staff")
    post = _post(a)
    ids = {
        "post": post["id"],
        "comment": a.post(f"/api/hub/posts/{post['id']}/comments", json={"body": "c"}).get_json()["id"],
        "offer": a.post("/api/hub/offers", json=offer_payload()).get_json()["id"],
        "event": a.post(
            "/api/hub/events", json={"title": "E", "kind": "social", "starts_at": "2030-01-01T10:00:00+00:00"}
        ).get_json()["id"],
        "member": hub.member(a)["id"],
    }
    conv = b.post("/api/hub/conversations", json={"member_id": hub.member(a)["id"]}).get_json()["id"]
    ids["message"] = a.post(f"/api/hub/conversations/{conv}/messages", json={"body": "dm text"}).get_json()["id"]
    resp = b.post("/api/hub/reports", json={"target_type": target, "target_id": ids[target], "reason": "spam"})
    assert resp.status_code == 201, resp.get_json()
    assert (
        b.post("/api/hub/reports", json={"target_type": target, "target_id": ids[target], "reason": "spam"}).status_code
        == 409
    )
    assert b.get("/api/hub/moderation/reports").status_code == 403
    queue = hub.login(platform_admin).get("/api/hub/moderation/reports").get_json()["reports"]
    assert target in {r["target_type"] for r in queue}
    if target == "message":
        # an outsider can't report a message in someone else's conversation
        outsider = hub.login(hub.add_user("a"))
        assert (
            outsider.post(
                "/api/hub/reports", json={"target_type": "message", "target_id": ids["message"], "reason": "spam"}
            ).status_code
            == 404
        )
        row = [r for r in queue if r["target_type"] == "message"][0]
        assert row["content"] == "dm text"


def test_ac31_resolve_removes_content_and_suspends_with_audit(hub, platform_admin):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    post = _post(a, "buy my stuff spam")
    b.post("/api/hub/reports", json={"target_type": "post", "target_id": post["id"], "reason": "spam"})
    admin = hub.login(platform_admin)
    report = admin.get("/api/hub/moderation/reports").get_json()["reports"][0]
    resp = admin.post(
        f"/api/hub/moderation/reports/{report['id']}",
        json={"outcome": "actioned", "remove_content": True, "suspend_member": True, "note": "spam"},
    )
    assert resp.status_code == 200
    assert post["id"] not in {p["id"] for p in b.get("/api/hub/feed").get_json()["posts"]}
    assert a.get("/api/hub/feed").status_code == 403
    actions = {e["action"] for e in admin.get("/api/hub/moderation/audit").get_json()["events"]}
    assert {"content_removed", "member_suspended_platform", "report_resolved"} <= actions
    from app.features.hub.models import HubAuditEvent

    row = (
        hub.db.query(HubAuditEvent)
        .filter(HubAuditEvent.action == "report_resolved")
        .order_by(HubAuditEvent.created_at.desc())
        .first()
    )
    assert row.actor_user_id == platform_admin.id
    assert admin.post(f"/api/hub/moderation/reports/{report['id']}", json={"outcome": "dismissed"}).status_code == 409
    assert (
        b.put(f"/api/hub/moderation/members/{hub.member(b)['id']}/suspension", json={"suspended": True}).status_code
        == 403
    )


@pytest.mark.parametrize("blocker", ["actor", "viewer"])
def test_ac29_block_hides_existing_notifications_and_participation_counts(hub, platform_admin, blocker):
    from datetime import timedelta

    from app.core.utils.time import utc_now

    viewer, actor = hub.login(platform_admin), hub.login("a_staff")
    viewer_id, actor_id = hub.member(viewer)["id"], hub.member(actor)["id"]
    group = viewer.post("/api/hub/groups", json={"name": "Members together", "category": "interest"})
    assert group.status_code == 201
    group_url = f"/api/hub/groups/{group.get_json()['id']}"
    assert actor.put(f"{group_url}/membership").status_code == 200
    event = viewer.post(
        "/api/hub/events",
        json={"title": "Producer meetup", "kind": "social", "starts_at": (utc_now() + timedelta(days=1)).isoformat()},
    )
    assert event.status_code == 201
    event_url = f"/api/hub/events/{event.get_json()['id']}"
    assert actor.put(f"{event_url}/rsvp", json={"status": "going"}).status_code == 200
    assert viewer.get(event_url).get_json()["counts"]["going"] == 1
    group_before = viewer.get(group_url).get_json()["member_count"]
    assert actor_id in {m["id"] for m in viewer.get(group_url).get_json()["members"]}
    assert viewer.get("/api/hub/unread").get_json()["notifications"] == 1

    client, target = (actor, viewer_id) if blocker == "actor" else (viewer, actor_id)
    assert client.put(f"/api/hub/blocks/{target}").status_code == 200
    assert viewer.get("/api/hub/notifications").get_json()["notifications"] == []
    assert viewer.get("/api/hub/unread").get_json()["notifications"] == 0
    event_after = viewer.get(event_url).get_json()
    assert event_after["counts"]["going"] == 0
    assert event_after["going"] == []
    assert (
        next(e for e in viewer.get("/api/hub/events").get_json()["events"] if e["id"] == event_after["id"])["counts"][
            "going"
        ]
        == 0
    )
    group_after = viewer.get(group_url).get_json()
    assert group_after["member_count"] == group_before - 1
    assert actor_id not in {m["id"] for m in group_after["members"]}
    assert (
        next(g for g in viewer.get("/api/hub/groups").get_json()["groups"] if g["id"] == group_after["id"])[
            "member_count"
        ]
        == group_before - 1
    )


def test_ac37_order_history_and_notifications_follow_both_organisations(hub):
    from tests.hub.conftest import offer_payload

    seller, buyer = hub.login("a_admin"), hub.login("b_staff")
    offer = seller.post("/api/hub/offers", json=offer_payload())
    assert offer.status_code == 201
    request = buyer.post(f"/api/hub/offers/{offer.get_json()['id']}/order-requests", json={"quantity": 1})
    assert request.status_code == 201
    url = f"/api/hub/order-requests/{request.get_json()['id']}"
    assert seller.patch(url, json={"status": "accepted"}).status_code == 200
    for org, client, side in (("a", buyer, "sent"), ("b", seller, "received")):
        history = f"/api/hub/order-requests?side={side}"
        assert len(client.get(history).get_json()["requests"]) == 1
        assert client.get("/api/hub/unread").get_json()["notifications"] == 1
        hub.switch(org, "offers", False)
        assert client.get(history).get_json()["requests"] == []
        assert client.get("/api/hub/notifications").get_json()["notifications"] == []
        assert client.get("/api/hub/unread").get_json()["notifications"] == 0
        if org == "b":
            assert seller.patch(url, json={"status": "accepted"}).status_code == 404
        hub.switch(org, "offers", None)
