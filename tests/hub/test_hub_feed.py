"""HUB-FEED: the chronological feed, comments and reactions (spec AC15-AC17)."""

from __future__ import annotations

from tests.hub.conftest import offer_payload


def _post(c, body="Hello Hub", kind="update", **kw):
    resp = c.post("/api/hub/posts", json={"kind": kind, "body": body, **kw})
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


def test_ac15_feed_is_chronological_and_cross_business(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    first = _post(a, "first")
    second = _post(b, "second", kind="question")
    third = _post(a, "third", kind="launch")
    feed = b.get("/api/hub/feed").get_json()["posts"]
    ids = [p["id"] for p in feed]
    assert ids.index(third["id"]) < ids.index(second["id"]) < ids.index(first["id"])


def test_ac15_offer_posts_must_link_own_live_offer(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    offer = a.post("/api/hub/offers", json=offer_payload()).get_json()
    assert b.post("/api/hub/posts", json={"kind": "offer", "body": "x", "offer_id": offer["id"]}).status_code == 400
    assert a.post("/api/hub/posts", json={"kind": "offer", "body": "x"}).status_code == 400
    post = _post(a, "Members deal", kind="offer", offer_id=offer["id"])
    assert post["offer"]["id"] == offer["id"]
    assert a.post("/api/hub/posts", json={"kind": "story", "body": "x"}).status_code == 400  # system-only kind


def test_ac15_paging(hub):
    a = hub.login("a_staff")
    for i in range(22):
        _post(a, f"post {i}")
    page = a.get("/api/hub/feed").get_json()
    assert len(page["posts"]) == 20 and page["next"]
    rest = a.get(f"/api/hub/feed?after={page['next']}").get_json()
    assert not {p["id"] for p in page["posts"]} & {p["id"] for p in rest["posts"]}
    assert a.get("/api/hub/feed?after=not-a-cursor").status_code == 400


def test_ac16_comments_reactions_and_ownership(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    post = _post(a, "What botanicals do you forage?", kind="question")
    comment = b.post(f"/api/hub/posts/{post['id']}/comments", json={"body": "Kawakawa!"})
    assert comment.status_code == 201
    comment = comment.get_json()
    listed = a.get(f"/api/hub/posts/{post['id']}/comments").get_json()["comments"]
    assert [c["body"] for c in listed] == ["Kawakawa!"]
    r1 = b.post(f"/api/hub/posts/{post['id']}/reactions", json={"kind": "like"}).get_json()
    assert r1["reactions"]["like"] == 1 and r1["my_reactions"] == ["like"]
    r2 = b.post(f"/api/hub/posts/{post['id']}/reactions", json={"kind": "like"}).get_json()
    assert r2["reactions"]["like"] == 0
    assert b.post(f"/api/hub/posts/{post['id']}/reactions", json={"kind": "angry"}).status_code == 400
    kinds = {n["kind"] for n in a.get("/api/hub/notifications").get_json()["notifications"]}
    assert {"comment", "reaction"} <= kinds
    # Only authors edit or delete.
    assert b.patch(f"/api/hub/posts/{post['id']}", json={"body": "mine now"}).status_code == 404
    assert b.delete(f"/api/hub/posts/{post['id']}").status_code == 404
    assert a.patch(f"/api/hub/comments/{comment['id']}", json={"body": "no"}).status_code == 404
    assert a.delete(f"/api/hub/comments/{comment['id']}").status_code == 404
    assert b.patch(f"/api/hub/comments/{comment['id']}", json={"body": "Kawakawa and horopito"}).status_code == 200
    assert a.patch(f"/api/hub/posts/{post['id']}", json={"body": "Edited"}).get_json()["edited"] is True
    assert b.delete(f"/api/hub/comments/{comment['id']}").status_code == 200
    assert a.delete(f"/api/hub/posts/{post['id']}").status_code == 200
    assert post["id"] not in {p["id"] for p in b.get("/api/hub/feed").get_json()["posts"]}
    assert b.get(f"/api/hub/posts/{post['id']}").status_code == 404


def test_ac17_blocks_hide_posts_comments_and_counts_both_ways(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    a_post = _post(a, "from A")
    b_post = _post(b, "from B")
    b.post(f"/api/hub/posts/{a_post['id']}/comments", json={"body": "B comments"})
    b.post(f"/api/hub/posts/{a_post['id']}/reactions", json={"kind": "like"})
    b_member = hub.member(b)
    assert a.put(f"/api/hub/blocks/{b_member['id']}").status_code == 200
    for viewer, hidden in ((a, b_post["id"]), (b, a_post["id"])):
        assert hidden not in {p["id"] for p in viewer.get("/api/hub/feed").get_json()["posts"]}
    mine = [p for p in a.get("/api/hub/feed").get_json()["posts"] if p["id"] == a_post["id"]][0]
    assert mine["comment_count"] == 0 and mine["reactions"]["like"] == 0
    assert a.get(f"/api/hub/posts/{a_post['id']}/comments").get_json()["comments"] == []
    assert b.get(f"/api/hub/posts/{a_post['id']}").status_code == 404
    a.delete(f"/api/hub/blocks/{b_member['id']}")
    assert b_post["id"] in {p["id"] for p in a.get("/api/hub/feed").get_json()["posts"]}
