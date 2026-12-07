"""Regressions for the security-audit findings on Producer Hub (.agents/reports/producer_hub/security-audit.md)."""

from __future__ import annotations

import pytest

from app.core.db.models.user import UserRole
from app.features.hub.services.common import InvalidError
from app.features.hub.services.stories import embed_url


def _published_story(hub, admin_user, *, note=None):
    admin = hub.login(admin_user)
    biz = hub.login("a_admin").get("/api/hub/business").get_json()["id"]
    story = admin.post(
        "/api/hub/stories", json={"business_id": biz, "title": "Story", "visibility": "public"}
    ).get_json()
    admin.post(f"/api/hub/stories/{story['id']}/request-approval")
    hub.login("a_admin").post(f"/api/hub/stories/{story['id']}/decision", json={"approve": True, "note": note})
    admin.post(f"/api/hub/stories/{story['id']}/publish")
    return story


def test_f1_approval_note_and_working_copy_stay_between_biz_e_and_the_business(hub, platform_admin):
    story = _published_story(hub, platform_admin, note="please drop the line about our supplier Acme")
    other = hub.login("b_staff")  # a member of another business
    for body in (
        other.get("/api/hub/stories").data.decode(),
        other.get(f"/api/hub/stories/{story['id']}").data.decode(),
    ):
        assert "Acme" not in body and "approval_note" not in body and "media_links" not in body
    featured = hub.login("a_admin").get(f"/api/hub/stories/{story['id']}").get_json()
    assert featured["approval_note"] == "please drop the line about our supplier Acme"


def test_f2_no_email_text_as_a_display_name(hub):
    user = hub.add_user("a")  # no first or last name
    me = hub.member(hub.login(user))
    assert me["display_name"] == "Hub member"
    listed = hub.login("b_staff").get("/api/hub/members?q=hub-a").get_json()["members"]
    assert not any(user.email.split("@")[0] in m["name"] for m in listed)


def test_f3_story_post_follows_the_featured_business(hub, platform_admin):
    story = _published_story(hub, platform_admin)
    viewer = hub.login("a_staff")

    def visible():
        return any(p["story_id"] == story["id"] for p in viewer.get("/api/hub/feed").get_json()["posts"])

    assert visible()
    hub.switch("a", "stories", False)
    hub.switch("a", "stories", None)
    hub.entitle("a", on=False)
    other = hub.login("b_staff")
    assert not any(p["story_id"] == story["id"] for p in other.get("/api/hub/feed").get_json()["posts"])


def test_f3_story_post_hidden_when_featured_org_switches_stories_off(hub, platform_admin):
    story = _published_story(hub, platform_admin)
    b = hub.login("b_staff")
    assert any(p["story_id"] == story["id"] for p in b.get("/api/hub/feed").get_json()["posts"])
    hub.switch("a", "stories", False)
    assert not any(p["story_id"] == story["id"] for p in b.get("/api/hub/feed").get_json()["posts"])


def _stored_notifications(hub, member_id) -> int:
    """Notification rows in the DB, not what the API shows.

    `/api/hub/notifications` hides a blocked actor's rows (AC29), so counting through it can't tell "never
    created" from "created and hidden": a test built on it stays green with the block guard deleted.
    """
    from app.features.hub.models import HubNotification

    hub.db.expire_all()
    return hub.db.query(HubNotification).filter(HubNotification.member_id == member_id).count()


def test_f4_blocked_members_never_notify_through_any_path(hub):
    from tests.hub.conftest import offer_payload

    a, b = hub.login("a_staff"), hub.login("b_staff")
    offer = a.post("/api/hub/offers", json=offer_payload()).get_json()
    req = b.post(f"/api/hub/offers/{offer['id']}/order-requests", json={"quantity": 1}).get_json()
    requester_id = hub.member(b)["id"]
    a.put(f"/api/hub/blocks/{requester_id}")
    before = _stored_notifications(hub, requester_id)
    assert a.patch(f"/api/hub/order-requests/{req['id']}", json={"status": "declined"}).status_code == 200
    assert _stored_notifications(hub, requester_id) == before


def test_f4_order_request_does_not_notify_a_seller_who_blocked_the_requester(hub):
    """The audit's P4 probe: the seller had blocked Ben, Ben then asked to order, and the seller got a notification."""
    from tests.hub.conftest import offer_payload

    a, b = hub.login("a_staff"), hub.login("b_staff")
    offer = a.post("/api/hub/offers", json=offer_payload()).get_json()
    seller_id = hub.member(a)["id"]
    order = f"/api/hub/offers/{offer['id']}/order-requests"
    # Control: while nobody is blocked an order request does notify the seller. Without it the assertion
    # below could pass because the notify path never ran at all.
    assert b.post(order, json={"quantity": 1}).status_code == 201
    assert _stored_notifications(hub, seller_id) == 1
    a.put(f"/api/hub/blocks/{hub.member(b)['id']}")
    # The request itself still goes through (the audit's `status 201`); only the notification is withheld.
    assert b.post(order, json={"quantity": 1}).status_code == 201
    assert _stored_notifications(hub, seller_id) == 1


def test_f4_event_cancellation_does_not_notify_a_blocked_member(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    ev = a.post(
        "/api/hub/events", json={"title": "E", "kind": "social", "starts_at": "2030-01-01T10:00:00+00:00"}
    ).get_json()
    assert b.put(f"/api/hub/events/{ev['id']}/rsvp", json={"status": "going"}).status_code == 200
    guest_id = hub.member(b)["id"]
    a.put(f"/api/hub/blocks/{guest_id}")
    before = _stored_notifications(hub, guest_id)
    assert a.post(f"/api/hub/events/{ev['id']}/cancel").status_code == 200  # the action itself goes through
    assert _stored_notifications(hub, guest_id) == before


def test_f5_group_members_hide_blocked(hub, platform_admin):
    admin = hub.login(platform_admin)
    g = admin.post("/api/hub/groups", json={"name": "Blocky", "category": "interest"}).get_json()
    a, b = hub.login("a_staff"), hub.login("b_staff")
    a.put(f"/api/hub/groups/{g['id']}/membership")
    b.put(f"/api/hub/groups/{g['id']}/membership")
    b_id = hub.member(b)["id"]
    assert b_id in {m["id"] for m in a.get(f"/api/hub/groups/{g['id']}").get_json()["members"]}
    a.put(f"/api/hub/blocks/{b_id}")
    assert b_id not in {m["id"] for m in a.get(f"/api/hub/groups/{g['id']}").get_json()["members"]}


def test_f6_conversation_closes_when_the_other_business_switches_dms_off(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    conv = a.post("/api/hub/conversations", json={"member_id": hub.member(b)["id"]}).get_json()["id"]
    a.post(f"/api/hub/conversations/{conv}/messages", json={"body": "hi"})
    hub.switch("b", "dms", False)
    assert a.get(f"/api/hub/conversations/{conv}").status_code == 404
    assert conv not in {c["id"] for c in a.get("/api/hub/conversations").get_json()["conversations"]}
    assert a.post(f"/api/hub/conversations/{conv}/messages", json={"body": "x"}).status_code == 403


def test_f7_external_links_carry_rel():
    from pathlib import Path

    js = Path("app/features/hub/frontend/static/hub-core.js").read_text()
    assert "noopener noreferrer nofollow" in js


def test_f8_reports_only_on_what_the_reporter_can_see(hub):
    a, b = hub.login("a_staff"), hub.login("b_staff")
    post = a.post("/api/hub/posts", json={"kind": "update", "body": "p"}).get_json()
    comment = a.post(f"/api/hub/posts/{post['id']}/comments", json={"body": "c"}).get_json()
    a.delete(f"/api/hub/comments/{comment['id']}")
    assert (
        b.post(
            "/api/hub/reports", json={"target_type": "comment", "target_id": comment["id"], "reason": "spam"}
        ).status_code
        == 404
    )
    leaver = hub.add_user("a", name="Gone")
    gone = hub.member(hub.login(leaver))
    leaver.is_active = False
    hub.db.commit()
    assert (
        b.post(
            "/api/hub/reports", json={"target_type": "member", "target_id": gone["id"], "reason": "spam"}
        ).status_code
        == 404
    )
    import uuid

    assert (
        b.post(
            "/api/hub/reports", json={"target_type": "event", "target_id": str(uuid.uuid4()), "reason": "spam"}
        ).status_code
        == 404
    )


def test_f9_no_edits_while_the_business_reviews(hub, platform_admin):
    admin = hub.login(platform_admin)
    biz = hub.login("a_admin").get("/api/hub/business").get_json()["id"]
    story = admin.post("/api/hub/stories", json={"business_id": biz, "title": "S"}).get_json()
    admin.post(f"/api/hub/stories/{story['id']}/request-approval")
    assert admin.patch(f"/api/hub/stories/{story['id']}", json={"visibility": "public"}).status_code == 409


def test_f11_unread_poll_is_a_bounded_number_of_queries(hub):
    from sqlalchemy import event

    from app.core.db import engine

    a = hub.login("a_staff")
    for i in range(6):
        other = hub.add_user("b", UserRole.MEMBER, f"P{i}")
        oc = hub.login(other)
        conv = oc.post("/api/hub/conversations", json={"member_id": hub.member(a)["id"]}).get_json()["id"]
        oc.post(f"/api/hub/conversations/{conv}/messages", json={"body": "hi"})
    count = {"n": 0}

    def _count(*_args, **_kwargs):
        count["n"] += 1

    event.listen(engine, "before_cursor_execute", _count)
    try:
        resp = a.get("/api/hub/unread")
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    assert resp.get_json()["messages"] == 6
    assert count["n"] < 40, count["n"]


@pytest.mark.parametrize("vimeo_id", ["\u00b2", "\u0661\u0662\u0663", "12\u00b3"])
def test_f12_vimeo_id_must_be_ascii_digits(vimeo_id):
    """`str.isdigit()` accepts superscripts and Arabic-Indic digits; the id check must not."""
    with pytest.raises(InvalidError):
        embed_url(f"https://vimeo.com/{vimeo_id}")


def test_f12_a_plain_ascii_vimeo_id_still_embeds():
    assert embed_url("https://vimeo.com/123456789") == "https://player.vimeo.com/video/123456789"
