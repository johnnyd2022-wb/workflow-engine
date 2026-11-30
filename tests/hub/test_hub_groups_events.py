"""HUB-GROUPS and HUB-EVENTS (spec AC21-AC24, A11)."""

from __future__ import annotations

from datetime import timedelta

from app.core.utils.time import utc_now


def test_ac21_admin_groups_are_active_member_groups_are_proposals(hub, platform_admin):
    admin = hub.login(platform_admin)
    g = admin.post("/api/hub/groups", json={"name": "Wellington makers", "category": "region"}).get_json()
    assert g["status"] == "active"
    member = hub.login("a_staff")
    p = member.post("/api/hub/groups", json={"name": "Botanical foragers", "category": "interest"})
    assert p.status_code == 201 and p.get_json()["status"] == "proposed"
    p = p.get_json()
    other = hub.login("b_staff")
    assert p["id"] not in {x["id"] for x in other.get("/api/hub/groups").get_json()["groups"]}
    assert p["id"] not in {x["id"] for x in other.get("/api/hub/groups?status=proposed").get_json()["groups"]}
    assert other.get(f"/api/hub/groups/{p['id']}").status_code == 404
    assert other.get(f"/api/hub/groups/{p['id']}/posts").status_code == 404
    assert p["id"] in {x["id"] for x in member.get("/api/hub/groups?status=proposed").get_json()["groups"]}
    assert p["id"] in {x["id"] for x in admin.get("/api/hub/groups?status=proposed").get_json()["groups"]}
    assert member.post("/api/hub/groups", json={"name": "Wellington makers", "category": "region"}).status_code == 409
    assert member.post("/api/hub/groups", json={"name": "x", "category": "nonsense"}).status_code == 400


def test_ac21_three_open_proposals_at_most(hub):
    c = hub.login("a_staff")
    for i in range(3):
        assert c.post("/api/hub/groups", json={"name": f"Idea {i}", "category": "interest"}).status_code == 201
    assert c.post("/api/hub/groups", json={"name": "Idea 4", "category": "interest"}).status_code == 409


def test_ac22_approve_join_post_and_feed(hub, platform_admin):
    member = hub.login("a_staff")
    p = member.post("/api/hub/groups", json={"name": "Still nerds", "category": "interest"}).get_json()
    other = hub.login("b_staff")
    assert other.post(f"/api/hub/groups/{p['id']}/decision", json={"approve": True}).status_code == 403
    admin = hub.login(platform_admin)
    assert admin.post(f"/api/hub/groups/{p['id']}/decision", json={"approve": True}).get_json()["status"] == "active"
    assert any(n["kind"] == "group" for n in member.get("/api/hub/notifications").get_json()["notifications"])
    # proposer is a member; a non-member can't post until they join
    assert other.post("/api/hub/posts", json={"kind": "update", "body": "hi", "group_id": p["id"]}).status_code == 403
    post = member.post(
        "/api/hub/posts", json={"kind": "question", "body": "Column or pot?", "group_id": p["id"]}
    ).get_json()
    assert post["group"]["id"] == p["id"]
    assert post["id"] not in {x["id"] for x in other.get("/api/hub/feed").get_json()["posts"]}
    assert post["id"] in {x["id"] for x in other.get(f"/api/hub/groups/{p['id']}/posts").get_json()["posts"]}
    other.put(f"/api/hub/groups/{p['id']}/membership")
    assert post["id"] in {x["id"] for x in other.get("/api/hub/feed").get_json()["posts"]}
    assert (
        other.post("/api/hub/posts", json={"kind": "update", "body": "joined", "group_id": p["id"]}).status_code == 201
    )
    other.delete(f"/api/hub/groups/{p['id']}/membership")
    assert post["id"] not in {x["id"] for x in other.get("/api/hub/feed").get_json()["posts"]}


def test_ac22_rejected_proposal(hub, platform_admin):
    member = hub.login("a_staff")
    p = member.post("/api/hub/groups", json={"name": "Duplicate-ish", "category": "industry"}).get_json()
    hub.login(platform_admin).post(
        f"/api/hub/groups/{p['id']}/decision", json={"approve": False, "note": "Use Distillers"}
    )
    mine = member.get("/api/hub/groups?status=proposed").get_json()["groups"]
    assert [g["status"] for g in mine if g["id"] == p["id"]] == ["rejected"]
    assert member.get(f"/api/hub/groups/{p['id']}").status_code == 404


def _event(c, **kw):
    start = utc_now() + timedelta(days=3)
    body = {
        "title": "Gin tasting",
        "kind": "tasting",
        "starts_at": start.isoformat(),
        "ends_at": (start + timedelta(hours=2)).isoformat(),
        "location": "The Still Room",
    }
    body.update(kw)
    return c.post("/api/hub/events", json=body)


def test_ac23_create_edit_cancel_own_only(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    start = utc_now() + timedelta(days=1)
    assert _event(a, ends_at=(start - timedelta(hours=1)).isoformat(), starts_at=start.isoformat()).status_code == 400
    assert _event(a, kind="rave").status_code == 400
    ev = _event(a, capacity=2)
    assert ev.status_code == 201
    ev = ev.get_json()
    assert b.patch(f"/api/hub/events/{ev['id']}", json={"title": "mine"}).status_code == 404
    assert b.post(f"/api/hub/events/{ev['id']}/cancel").status_code == 404
    assert (
        a.patch(f"/api/hub/events/{ev['id']}", json={"title": "Autumn gin tasting"}).get_json()["title"]
        == "Autumn gin tasting"
    )


def test_ac24_rsvps_capacity_order_and_cancel(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    later = _event(a, title="Later", starts_at=(utc_now() + timedelta(days=9)).isoformat(), ends_at=None).get_json()
    soon = _event(
        a, title="Soon", capacity=1, starts_at=(utc_now() + timedelta(days=2)).isoformat(), ends_at=None
    ).get_json()
    titles = [e["title"] for e in b.get("/api/hub/events").get_json()["events"]]
    assert titles.index("Soon") < titles.index("Later")
    assert b.put(f"/api/hub/events/{soon['id']}/rsvp", json={"status": "going"}).get_json()["counts"]["going"] == 1
    third = hub.login("a_sales")
    assert third.put(f"/api/hub/events/{soon['id']}/rsvp", json={"status": "going"}).status_code == 409
    assert third.put(f"/api/hub/events/{soon['id']}/rsvp", json={"status": "maybe"}).status_code == 200
    assert b.put(f"/api/hub/events/{soon['id']}/rsvp", json={"status": "going"}).status_code == 200  # already going
    a.post(f"/api/hub/events/{later['id']}/cancel")
    assert b.put(f"/api/hub/events/{later['id']}/rsvp", json={"status": "going"}).status_code == 409
    assert any(n["kind"] == "event" for n in a.get("/api/hub/notifications").get_json()["notifications"])
