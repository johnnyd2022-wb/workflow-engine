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


def _attended_event(hub, host, title, guests):
    ev = _event(host, title=title).get_json()
    for guest in guests:
        going = hub.login(guest).put(f"/api/hub/events/{ev['id']}/rsvp", json={"status": "going"})
        assert going.status_code == 200, going.get_json()
    return ev


def _sent_cancellations(hub, title):
    """Who has a stored notice. The notifications API also hides blocked actors, so it can't show this."""
    from app.features.hub.models import HubMember, HubNotification

    names = {user.id: key for key, user in hub.users.items()}
    hub.db.expire_all()
    rows = (
        hub.db.query(HubMember.user_id)
        .join(HubNotification, HubNotification.member_id == HubMember.id)
        .filter(HubNotification.title == f"{title} was cancelled", HubMember.user_id.in_(list(names)))
        .all()
    )
    return sorted(names[user_id] for (user_id,) in rows)


def test_cancel_tells_each_attendee_who_wants_to_hear_it(hub):
    from app.features.hub.models import HubMember

    host = hub.login("a_staff")
    for key, name in (("b_extra", "Bo"), ("b_maybe", "May"), ("b_elsewhere", "Eli"), ("b_gone", "Gus")):
        hub.users[key] = hub.add_user("b", name=name)
    guests = ["b_staff", "b_extra", "b_admin", "a_sales", "a_admin", "a_staff"]  # the host goes too
    ev = _attended_event(hub, host, "Harvest tasting", [*guests, "b_gone"])
    maybe = hub.login("b_maybe").put(f"/api/hub/events/{ev['id']}/rsvp", json={"status": "maybe"})
    assert maybe.status_code == 200, maybe.get_json()
    _attended_event(hub, host, "Another night", ["b_elsewhere"])  # going, but not to the cancelled one
    hub.db.query(HubMember).filter(HubMember.user_id == hub.users["b_gone"].id).update({"is_active": False})
    hub.db.commit()
    off = hub.login("a_sales").put("/api/hub/me/notification-preferences", json={"prefs": {"event": False}})
    assert off.status_code == 200, off.get_json()
    a_admin_id = hub.member(hub.login("a_admin"))["id"]
    assert host.put(f"/api/hub/blocks/{a_admin_id}").status_code == 200  # the host blocked this guest
    host_id = hub.member(host)["id"]
    assert hub.login("b_admin").put(f"/api/hub/blocks/{host_id}").status_code == 200  # this guest blocked the host

    assert host.post(f"/api/hub/events/{ev['id']}/cancel").status_code == 200

    assert _sent_cancellations(hub, "Harvest tasting") == ["b_extra", "b_staff"]


def test_cancel_reads_members_and_blocks_once_however_many_are_going(hub):
    from sqlalchemy import event

    from app.core.db import engine

    host = hub.login("a_staff")
    one = _attended_event(hub, host, "Small", ["b_staff"])
    many = _attended_event(hub, host, "Big", ["b_staff", "b_admin", "a_sales", "a_admin"])

    def lookups(event_id):
        statements = []

        def capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(" ".join(statement.split()))

        event.listen(engine, "before_cursor_execute", capture)
        try:
            assert host.post(f"/api/hub/events/{event_id}/cancel").status_code == 200
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        return {
            table: sum(1 for s in statements if s.startswith("SELECT") and table in s)
            for table in ("FROM hub_members", "FROM hub_blocks")
        }

    small, big = lookups(one["id"]), lookups(many["id"])
    assert all(small.values()), small  # the capture sees the reads it is counting
    assert big == small
