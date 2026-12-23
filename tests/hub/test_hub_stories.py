"""HUB-STORIES: biz-e writes, the featured business approves (spec AC25-AC27, AC38, AC41, A7, A26)."""

from __future__ import annotations

import pytest

from app.features.hub.services.stories import EMBED_HOSTS, embed_url
from tests.hub.conftest import offer_payload

YOUTUBE = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"


def _business_id(hub, who):
    return hub.login(who).get("/api/hub/business").get_json()["id"]


def _story(hub, admin, *, visibility="public"):
    resp = admin.post(
        "/api/hub/stories",
        json={
            "business_id": _business_id(hub, "a_admin"),
            "title": "Meet the makers of Autumn Gin",
            "summary": "A distillery in the hills",
            "body": "Para one.\n\nPara two.",
            "media": [{"kind": "video", "url": YOUTUBE}],
            "visibility": visibility,
        },
    )
    assert resp.status_code == 201, resp.get_json()
    return resp.get_json()


@pytest.mark.parametrize(
    "url,expected",
    [
        (YOUTUBE, "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"),
        ("https://youtu.be/dQw4w9WgXcQ", "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ"),
        ("https://vimeo.com/123456789", "https://player.vimeo.com/video/123456789"),
        (
            "https://open.spotify.com/episode/4rOoJ6Egrf8K2IrywzwOMk",
            "https://open.spotify.com/embed/episode/4rOoJ6Egrf8K2IrywzwOMk",
        ),
    ],
)
def test_ac27_embed_urls_are_rebuilt_on_allowed_hosts(url, expected):
    assert embed_url(url) == expected
    assert any(expected.startswith(host) for host in EMBED_HOSTS)


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/watch?v=x",
        "http://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "javascript:alert(1)",
        "https://www.youtube.com/watch?v=<script>",
    ],
)
def test_ac27_off_list_embeds_refused(hub, platform_admin, url):
    admin = hub.login(platform_admin)
    resp = admin.post(
        "/api/hub/stories",
        json={"business_id": _business_id(hub, "a_admin"), "title": "x", "media": [{"kind": "video", "url": url}]},
    )
    assert resp.status_code == 400


def test_ac25_only_platform_admins_write_stories(hub, platform_admin):
    member = hub.login("a_admin")
    assert (
        member.post("/api/hub/stories", json={"business_id": _business_id(hub, "a_admin"), "title": "x"}).status_code
        == 403
    )
    story = _story(hub, hub.login(platform_admin))
    assert story["status"] == "draft"
    assert member.patch(f"/api/hub/stories/{story['id']}", json={"title": "y"}).status_code == 403
    assert member.post(f"/api/hub/stories/{story['id']}/publish").status_code == 403


def test_ac26_approval_flow_publish_and_reapproval(hub, platform_admin):
    admin = hub.login(platform_admin)
    story = _story(hub, admin)
    assert admin.post(f"/api/hub/stories/{story['id']}/publish").status_code == 409
    admin.post(f"/api/hub/stories/{story['id']}/request-approval")
    featured = hub.login("a_admin")
    assert any(n["kind"] == "story" for n in featured.get("/api/hub/notifications").get_json()["notifications"])
    other_org = hub.login("b_staff")
    assert other_org.post(f"/api/hub/stories/{story['id']}/decision", json={"approve": True}).status_code == 404
    assert featured.get(f"/api/hub/stories/{story['id']}").get_json()["can_approve"] is True
    assert (
        featured.post(f"/api/hub/stories/{story['id']}/decision", json={"approve": True}).get_json()["status"]
        == "approved"
    )
    assert admin.post(f"/api/hub/stories/{story['id']}/publish").get_json()["status"] == "published"
    feed = other_org.get("/api/hub/feed").get_json()["posts"]
    assert any(p["kind"] == "story" and p["story_id"] == story["id"] for p in feed)
    # an edit after approval needs approval again, and takes the story out of view
    assert (
        admin.patch(f"/api/hub/stories/{story['id']}", json={"title": "New title"}).get_json()["status"]
        == "awaiting_approval"
    )
    assert other_org.get(f"/api/hub/stories/{story['id']}").status_code == 404
    assert hub.client().get(f"/stories/{story['slug']}").status_code == 404


def test_a25_access_end_date_cannot_approve(hub, platform_admin):
    from datetime import timedelta

    from app.core.db.models.user import UserRole
    from app.core.utils.time import utc_now

    admin = hub.login(platform_admin)
    story = _story(hub, admin)
    admin.post(f"/api/hub/stories/{story['id']}/request-approval")
    temp = hub.add_user("a", UserRole.ADMIN, access_expires_at=utc_now() + timedelta(days=3))
    assert hub.login(temp).post(f"/api/hub/stories/{story['id']}/decision", json={"approve": True}).status_code == 403


def _published(hub, platform_admin, visibility="public"):
    admin = hub.login(platform_admin)
    story = _story(hub, admin, visibility=visibility)
    admin.post(f"/api/hub/stories/{story['id']}/request-approval")
    hub.login("a_admin").post(f"/api/hub/stories/{story['id']}/decision", json={"approve": True})
    admin.post(f"/api/hub/stories/{story['id']}/publish")
    return story


def test_ac27_public_story_page_and_no_offers(hub, platform_admin):
    hub.login("a_staff").post("/api/hub/offers", json=offer_payload(title="Secret member price", price="12.34"))
    story = _published(hub, platform_admin)
    page = hub.client().get(f"/stories/{story['slug']}")
    assert page.status_code == 200
    html = page.data.decode()
    assert "Meet the makers of Autumn Gin" in html and "Para two." in html
    assert "https://www.youtube-nocookie.com/embed/dQw4w9WgXcQ" in html
    assert "Secret member price" not in html and "12.34" not in html
    assert "noindex" not in page.headers.get("X-Robots-Tag", "")
    csp = page.headers["Content-Security-Policy"]
    assert "frame-src " + " ".join(EMBED_HOSTS) in csp  # AC41
    assert "frame-src" not in hub.client().get("/").headers.get("Content-Security-Policy", "")
    assert hub.login("c_admin").get(f"/stories/{story['slug']}").status_code == 200  # another business reads it too


def test_ac27_members_only_and_unpublished_are_404_publicly(hub, platform_admin):
    story = _published(hub, platform_admin, visibility="members")
    assert hub.client().get(f"/stories/{story['slug']}").status_code == 404
    signed_in_outsider = hub.login("c_admin")
    assert signed_in_outsider.get(f"/stories/{story['slug']}").status_code == 404
    assert hub.login("b_staff").get(f"/api/hub/stories/{story['id']}").status_code == 200
    draft = _story(hub, hub.login(platform_admin))
    assert hub.client().get(f"/stories/{draft['slug']}").status_code == 404
    assert hub.login("b_staff").get(f"/api/hub/stories/{draft['id']}").status_code == 404
    assert hub.login("a_admin").get(f"/api/hub/stories/{draft['id']}").status_code == 200  # featured business (A26)


def test_ac26_featured_business_withdraws_consent(hub, platform_admin):
    story = _published(hub, platform_admin)
    featured = hub.login("a_admin")
    assert (
        featured.post(f"/api/hub/stories/{story['id']}/withdraw", json={"note": "Changed our minds"}).get_json()[
            "status"
        ]
        == "withdrawn"
    )
    assert hub.client().get(f"/stories/{story['slug']}").status_code == 404
    feed = hub.login("b_staff").get("/api/hub/feed").get_json()["posts"]
    assert not any(p["story_id"] == story["id"] for p in feed)
    admin = hub.login(platform_admin)
    assert admin.post(f"/api/hub/stories/{story['id']}/reopen").get_json()["status"] == "draft"


def test_ac38_public_story_404_when_featured_org_stories_off(hub, platform_admin):
    story = _published(hub, platform_admin)
    hub.switch("a", "stories", False)
    assert hub.client().get(f"/stories/{story['slug']}").status_code == 404
    hub.switch("a", "stories", None)
    hub.switch("a", "hub", False)
    assert hub.client().get(f"/stories/{story['slug']}").status_code == 404


def test_ac41_hub_story_page_csp(hub, platform_admin):
    story = _published(hub, platform_admin)
    page = hub.login("b_staff").get(f"/hub/stories/{story['id']}")
    assert page.status_code == 200
    assert "frame-src " + " ".join(EMBED_HOSTS) in page.headers["Content-Security-Policy"]
    assert "frame-src" not in hub.login("b_staff").get("/hub/offers").headers["Content-Security-Policy"]


@pytest.mark.parametrize("change", ["withdraw", "edit"])
def test_ac26_concurrent_change_invalidates_publication(hub, platform_admin, monkeypatch, change):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, get_ident

    from sqlalchemy.orm import Session

    from app.features.hub.models import HubStory

    admin = hub.login(platform_admin)
    publisher = hub.login(platform_admin)
    featured = hub.login("a_admin")
    story = _story(hub, admin)
    url = f"/api/hub/stories/{story['id']}"
    assert admin.post(f"{url}/request-approval").status_code == 200
    assert featured.post(f"{url}/decision", json={"approve": True}).status_code == 200

    main_thread = get_ident()
    read_approved = Event()
    changed = Event()
    original_get = Session.get

    def pause_after_read(self, entity, ident, *args, **kwargs):
        row = original_get(self, entity, ident, *args, **kwargs)
        if entity is HubStory and get_ident() != main_thread and not read_approved.is_set():
            assert row.status == "approved"
            read_approved.set()
            assert changed.wait(10)
        return row

    monkeypatch.setattr(Session, "get", pause_after_read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(publisher.post, f"{url}/publish")
        try:
            assert read_approved.wait(10)
            if change == "withdraw":
                assert featured.post(f"{url}/withdraw", json={}).status_code == 200
            else:
                assert admin.patch(url, json={"summary": "Revised copy"}).status_code == 200
                # Even a newly approved revision cannot be published by the earlier request.
                assert featured.post(f"{url}/decision", json={"approve": True}).status_code == 200
        finally:
            changed.set()
        assert result.result(timeout=10).status_code == 409
    assert hub.client().get(f"/stories/{story['slug']}").status_code == 404


def test_ac26_republished_feed_post_uses_new_summary(hub, platform_admin):
    story = _published(hub, platform_admin)
    admin = hub.login(platform_admin)
    featured = hub.login("a_admin")
    url = f"/api/hub/stories/{story['id']}"
    assert admin.patch(url, json={"summary": "An updated summary"}).status_code == 200
    assert featured.post(f"{url}/decision", json={"approve": True}).status_code == 200
    assert admin.post(f"{url}/publish").status_code == 200
    posts = featured.get("/api/hub/feed").get_json()["posts"]
    assert [p["body"] for p in posts if p["story_id"] == story["id"]] == ["An updated summary"]


@pytest.mark.parametrize("field", ["title", "visibility"])
def test_ac33_story_patch_rejects_required_null(hub, platform_admin, field):
    admin = hub.login(platform_admin)
    story = _story(hub, admin)
    response = admin.patch(f"/api/hub/stories/{story['id']}", json={field: None})
    assert response.status_code == 422
    assert field in response.get_json()["errors"]


def test_ac33_member_patch_rejects_required_null(hub):
    client = hub.login("a_staff")
    response = client.patch("/api/hub/me", json={"display_name": None})
    assert response.status_code == 422
    assert "display_name" in response.get_json()["errors"]


def test_ac37_story_admin_and_public_cta_observe_featured_switches(hub, platform_admin):
    story = _published(hub, platform_admin)
    admin = hub.login(platform_admin)
    url = f"/api/hub/stories/{story['id']}"
    public_url = f"/stories/{story['slug']}"
    hub.switch("a", "offers", False)
    hub.switch("a", "dms", False)
    page = hub.client().get(public_url)
    assert page.status_code == 200
    assert b"member offers" not in page.data.lower()
    assert b"can message them" not in page.data.lower()
    hub.switch("a", "stories", False)
    assert story["id"] not in {s["id"] for s in admin.get("/api/hub/stories").get_json()["stories"]}
    assert admin.get(url).status_code == 404
    assert admin.patch(url, json={"title": "Hidden"}).status_code == 404
    assert admin.post(f"{url}/withdraw", json={}).status_code == 404
    assert (
        admin.post("/api/hub/stories", json={"business_id": _business_id(hub, "a_admin"), "title": "New"}).status_code
        == 404
    )


def test_ac37_business_profile_includes_only_enabled_published_stories(hub, platform_admin):
    draft = _story(hub, hub.login(platform_admin))
    story = _published(hub, platform_admin)
    client = hub.login("b_staff")
    url = f"/api/hub/businesses/{_business_id(hub, 'a_admin')}"
    assert [s["id"] for s in client.get(url).get_json()["stories"]] == [story["id"]]
    assert draft["id"] != story["id"]
    for org in ("a", "b"):
        hub.switch(org, "stories", False)
        assert client.get(url).get_json()["stories"] == []
        hub.switch(org, "stories", None)
    assert [s["id"] for s in client.get(url).get_json()["stories"]] == [story["id"]]


def test_ac43_only_public_stories_include_social_links_and_metadata(hub, platform_admin):
    from html import unescape
    from re import search
    from urllib.parse import parse_qs, urlsplit

    private = _published(hub, platform_admin, visibility="members")
    assert hub.client().get(f"/stories/{private['slug']}").status_code == 404
    private_page = hub.login("b_staff").get(f"/hub/stories/{private['id']}")
    assert b"og:title" not in private_page.data
    assert b"data-story-share" not in private_page.data

    story = _published(hub, platform_admin)
    page = hub.client().get(f"/stories/{story['slug']}")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    canonical = unescape(search(r'<link rel="canonical" href="([^"]+)"', html)[1])
    assert urlsplit(canonical).path == f"/stories/{story['slug']}"
    assert f'<meta property="og:url" content="{canonical}">' in html
    assert '<meta property="og:title" content="Meet the makers of Autumn Gin">' in html
    assert '<meta property="og:description" content="A distillery in the hills">' in html
    assert urlsplit(search(r'<meta property="og:image" content="([^"]+)"', html)[1]).scheme == "https"
    assert '<meta name="twitter:card" content="summary_large_image">' in html
    assert "data-story-share" in html
    assert ">Copy link</button>" in html and ">Share</button>" in html
    for label, host, param in (
        ("LinkedIn", "www.linkedin.com", "url"),
        ("Facebook", "www.facebook.com", "u"),
        ("X", "twitter.com", "url"),
    ):
        url = urlsplit(unescape(search(r'<a [^>]*href="([^"]+)"[^>]*>' + label + r"</a>", html)[1]))
        assert url.scheme == "https" and url.netloc == host
        assert parse_qs(url.query)[param] == [canonical]
    assert search(r'<a [^>]*href="mailto:[^"]+"[^>]*>Email</a>', html)
    assert f'href="{YOUTUBE}"' in html and ">Watch on YouTube</a>" in html
