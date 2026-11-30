"""Anonymous Hub writing, accountability and visibility (AC45–AC49)."""

import pytest


def _create(client, path, **values):
    resp = client.post(f"/api/hub{path}", json=values)
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


@pytest.mark.parametrize("surface", ["feed", "group", "comment"])
def test_ac45_ac46_anonymous_payload_has_no_author_or_timestamp(hub, platform_admin, surface):
    author, viewer = hub.login("a_staff"), hub.login("b_staff")
    me = hub.member(author)
    if surface == "group":
        group = _create(hub.login(platform_admin), "/groups", name="Producer questions", category="interest")
        assert author.put(f"/api/hub/groups/{group['id']}/membership").status_code == 200
        create_path = "/posts"
        extra = {"group_id": group["id"], "kind": "question"}
        view_path, key = f"/groups/{group['id']}/posts", "posts"
    elif surface == "comment":
        post = _create(viewer, "/posts", body="Question for the crew", kind="question")
        create_path = view_path = f"/posts/{post['id']}/comments"
        extra, key = {}, "comments"
    else:
        create_path, view_path, key = "/posts", "/feed", "posts"
        extra = {"kind": "question"}
    created = _create(author, create_path, body="A private name, a public question", anonymous=True, **extra)
    assert created["anonymous"] is True and created["mine"] is True
    response = viewer.get(f"/api/hub{view_path}")
    assert response.status_code == 200
    item = next(row for row in response.get_json()[key] if row["id"] == created["id"])
    assert item["anonymous"] is True and item["mine"] is False
    assert item["author"] == {"name": "Anonymous member"}
    assert item["created_at"] is None
    for marker in (me["id"], me["display_name"], me["business"]["id"], str(hub.orgs["a"].id)):
        assert marker not in response.get_data(as_text=True)
    if surface == "comment":
        assert viewer.get("/api/hub/notifications").get_json()["notifications"] == []


def test_ac47_owner_can_edit_and_delete_anonymous_posts_and_comments(hub):
    author, other = hub.login("a_staff"), hub.login("b_staff")
    post = _create(author, "/posts", body="Original", kind="question", anonymous=True)
    comment = _create(author, f"/posts/{post['id']}/comments", body="A follow-up", anonymous=True)
    for path in (f"/api/hub/posts/{post['id']}", f"/api/hub/comments/{comment['id']}"):
        assert other.patch(path, json={"body": "Others cannot edit"}).status_code == 404
        assert other.delete(path).status_code == 404
        assert author.patch(path, json={"body": "Revised"}).status_code == 200
    assert author.get(f"/api/hub/posts/{post['id']}").get_json()["anonymous"] is True
    assert author.delete(f"/api/hub/comments/{comment['id']}").status_code == 200
    assert author.delete(f"/api/hub/posts/{post['id']}").status_code == 200


def test_ac48_concealed_block_and_moderation(hub, platform_admin):
    author, reader, moderator = hub.login("a_staff"), hub.login("b_staff"), hub.login(platform_admin)
    member = hub.member(author)
    normal = _create(author, "/posts", body="Named post", kind="update")
    anonymous = _create(author, "/posts", body="Anonymous post", kind="question", anonymous=True)
    assert moderator.get(f"/api/hub/posts/{anonymous['id']}").get_json()["author"] == {"name": "Anonymous member"}
    report = _create(reader, "/reports", target_type="post", target_id=anonymous["id"], reason="other")
    assert reader.get("/api/hub/moderation/reports").status_code == 403
    queue = moderator.get("/api/hub/moderation/reports").get_json()["reports"]
    assert next(r for r in queue if r["id"] == report["id"])["author_member_id"] == member["id"]
    blocked = reader.put("/api/hub/blocks/anonymous", json={"target_type": "post", "target_id": anonymous["id"]})
    assert blocked.status_code == 200 and blocked.get_json() == {"blocked": True}
    assert reader.get("/api/hub/blocks").get_json()["blocked"] == []
    assert reader.get(f"/api/hub/members/{member['id']}").status_code == 200
    assert reader.get(f"/api/hub/posts/{normal['id']}").status_code == 200
    assert reader.get(f"/api/hub/posts/{anonymous['id']}").status_code == 404
    reader_post = _create(reader, "/posts", body="Open comments", kind="update")
    hidden = _create(author, "/posts", body="Future question", kind="question", anonymous=True)
    _create(author, f"/posts/{reader_post['id']}/comments", body="Future comment", anonymous=True)
    assert reader.get(f"/api/hub/posts/{hidden['id']}").status_code == 404
    assert reader.get(f"/api/hub/posts/{reader_post['id']}/comments").get_json()["comments"] == []
    result = moderator.post(
        f"/api/hub/moderation/reports/{report['id']}", json={"outcome": "actioned", "suspend_member": True}
    )
    assert result.status_code == 200
    assert author.post("/api/hub/posts", json={"body": "no", "kind": "update", "anonymous": True}).status_code == 403


def test_ac49_anonymity_has_its_own_switch_and_excludes_offers(hub):
    client = hub.login("a_staff")
    assert hub.member(client)["pillars"]["anonymous"] is True
    bad = client.post("/api/hub/posts", json={"body": "Offer", "kind": "offer", "anonymous": True})
    assert bad.status_code == 400 and "anonym" in bad.get_json()["error"].lower()
    hub.switch("a", "anonymous", False)
    assert hub.member(client)["pillars"]["anonymous"] is False
    assert (
        client.post("/api/hub/posts", json={"body": "Question", "kind": "question", "anonymous": True}).status_code
        == 404
    )
    post = _create(client, "/posts", body="Normal question", kind="question")
    assert (
        client.post(f"/api/hub/posts/{post['id']}/comments", json={"body": "Comment", "anonymous": True}).status_code
        == 404
    )


def test_ac46_anonymous_page_cursor_has_no_timestamp(hub):
    author, reader = hub.login("a_staff"), hub.login("b_staff")
    oldest = _create(author, "/posts", body="Before anonymous question", kind="update")
    anonymous = _create(author, "/posts", body="Anonymous page boundary", kind="question", anonymous=True)
    for i in range(19):
        _create(reader, "/posts", body=f"Later post {i}", kind="update")
    page = reader.get("/api/hub/feed").get_json()
    assert page["posts"][-1]["id"] == anonymous["id"]
    assert page["next"] == anonymous["id"]
    older = reader.get("/api/hub/feed", query_string={"after": page["next"]}).get_json()
    assert [post["id"] for post in older["posts"]] == [oldest["id"]]
