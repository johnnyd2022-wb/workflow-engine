"""Producer Hub pages (``/hub/*``) and the one public page, an approved public story.

Hub pages are shells: the page script (``static/hub.js``) fetches from ``/api/hub``. Each page says
which pillar it belongs to, so a switched-off pillar's pages are 404 (spec A14, AC37).
"""

from __future__ import annotations

from urllib.parse import quote, urlencode

from flask import Blueprint, abort, g, redirect, render_template, url_for

from app.core.db import db_session
from app.core.security.permissions import requires_auth
from app.features.hub.routes import gate
from app.features.hub.routes.gate import NOINDEX, viewer
from app.features.hub.services.common import HubError, parse_id
from app.features.hub.services.stories import EMBED_HOSTS

hub_pages = Blueprint("hub_pages", __name__, url_prefix="/hub", template_folder="../frontend/templates")
gate.install(hub_pages)

# Serves Hub's CSS and JS, and the public story page. ``hub_public.*`` is PUBLIC in the access policy.
hub_public = Blueprint(
    "hub_public",
    __name__,
    template_folder="../frontend/templates",
    static_folder="../frontend/static",
    static_url_path="/static/hub",
)

# Where /hub goes when the feed is off (spec A15).
_FALLBACK = (
    ("offers", "/hub/offers"),
    ("groups", "/hub/groups"),
    ("events", "/hub/events"),
    ("stories", "/hub/stories"),
    ("dms", "/hub/messages"),
)

NAV = (
    ("feed", "Feed", "/hub"),
    ("offers", "Offers", "/hub/offers"),
    ("members", "Members", "/hub/members"),
    ("dms", "Messages", "/hub/messages"),
    ("groups", "Groups", "/hub/groups"),
    ("events", "Events", "/hub/events"),
    ("stories", "Stories", "/hub/stories"),
)


def _initials(name: str) -> str:
    """Up to two letters for the org's avatar in Hub's top bar."""
    letters = [word[0] for word in name.split() if word[:1].isalnum()]
    return ("".join(letters[:2]) or "?").upper()


def _render(page: str, title: str, *, active: str, entity_id=None, pillar: str | None = None, story_embeds=False):
    v = viewer()
    if pillar is not None and not v.pillar(pillar):
        abort(404)
    if story_embeds:
        g.csp_frame_src = EMBED_HOSTS
    nav = [
        {"key": key, "label": label, "href": href, "active": key == active}
        for key, label, href in NAV
        if key == "members" or v.pillar(key)
    ]
    return render_template(
        "hub/page.html",
        hub_page=page,
        hub_title=title,
        hub_entity_id=entity_id,
        hub_nav=nav,
        hub_pillars={k: val for k, val in v.switches.items() if k != "hub"},
        hub_viewer=v,
        hub_org_name=getattr(g, "org_name", None) or "Your business",
        hub_org_initials=_initials(getattr(g, "org_name", None) or ""),
        active_page="hub",
        robots=NOINDEX,
    )


def _entity(value):
    try:
        return str(parse_id(value))
    except HubError:
        abort(404)


@hub_pages.route("", methods=["GET"])
@requires_auth
def hub_home():
    v = viewer()
    if not v.pillar("feed"):
        for pillar, href in _FALLBACK:
            if v.pillar(pillar):
                return redirect(href)
        return redirect("/hub/profile")
    return _render("feed", "Hub", active="feed")


@hub_pages.route("/posts/<post_id>", methods=["GET"])
@requires_auth
def post_page(post_id):
    return _render("post", "Post", active="feed", entity_id=_entity(post_id), pillar="feed")


@hub_pages.route("/offers", methods=["GET"])
@requires_auth
def offers_page():
    return _render("offers", "Member offers", active="offers", pillar="offers")


@hub_pages.route("/offers/new", methods=["GET"])
@requires_auth
def new_offer_page():
    return _render("offer-form", "New offer", active="offers", entity_id="new", pillar="offers")


@hub_pages.route("/offers/<offer_id>", methods=["GET"])
@requires_auth
def offer_page(offer_id):
    return _render("offer", "Offer", active="offers", entity_id=_entity(offer_id), pillar="offers")


@hub_pages.route("/offers/<offer_id>/edit", methods=["GET"])
@requires_auth
def edit_offer_page(offer_id):
    return _render("offer-form", "Edit offer", active="offers", entity_id=_entity(offer_id), pillar="offers")


@hub_pages.route("/members", methods=["GET"])
@requires_auth
def members_page():
    return _render("members", "Members", active="members")


@hub_pages.route("/members/<member_id>", methods=["GET"])
@requires_auth
def member_page(member_id):
    return _render("member", "Member", active="members", entity_id=_entity(member_id))


@hub_pages.route("/businesses/<business_id>", methods=["GET"])
@requires_auth
def business_page(business_id):
    return _render("business", "Business", active="members", entity_id=_entity(business_id))


@hub_pages.route("/messages", methods=["GET"])
@requires_auth
def messages_page():
    return _render("messages", "Messages", active="dms", pillar="dms")


@hub_pages.route("/messages/<conversation_id>", methods=["GET"])
@requires_auth
def conversation_page(conversation_id):
    return _render("conversation", "Messages", active="dms", entity_id=_entity(conversation_id), pillar="dms")


@hub_pages.route("/groups", methods=["GET"])
@requires_auth
def groups_page():
    return _render("groups", "Groups", active="groups", pillar="groups")


@hub_pages.route("/groups/<group_id>", methods=["GET"])
@requires_auth
def group_page(group_id):
    return _render("group", "Group", active="groups", entity_id=_entity(group_id), pillar="groups")


@hub_pages.route("/events", methods=["GET"])
@requires_auth
def events_page():
    return _render("events", "Events", active="events", pillar="events")


@hub_pages.route("/events/<event_id>", methods=["GET"])
@requires_auth
def event_page(event_id):
    return _render("event", "Event", active="events", entity_id=_entity(event_id), pillar="events")


@hub_pages.route("/stories", methods=["GET"])
@requires_auth
def stories_page():
    return _render("stories", "Producer stories", active="stories", pillar="stories")


@hub_pages.route("/stories/<story_id>", methods=["GET"])
@requires_auth
def story_page(story_id):
    return _render("story", "Story", active="stories", entity_id=_entity(story_id), pillar="stories", story_embeds=True)


@hub_pages.route("/profile", methods=["GET"])
@requires_auth
def profile_page():
    return _render("profile", "Your Hub profile", active="")


@hub_pages.route("/notifications", methods=["GET"])
@requires_auth
def notifications_page():
    return _render("notifications", "Notifications", active="")


@hub_pages.route("/moderation", methods=["GET"])
@requires_auth
def moderation_page():
    if not viewer().is_platform_admin:
        abort(404)
    return _render("moderation", "Moderation", active="")


_PUBLIC_ORIGIN = "https://biz-e.app"


@hub_public.route("/stories/<slug>", methods=["GET"])  # nosemgrep: route-missing-requires-auth -- public story (AC27)
def public_story_page(slug):
    """An approved, published, public producer story. Indexable; holds no offers or member data."""
    from app.features.hub.services import stories

    if len(slug) > 100:
        abort(404)
    try:
        story = stories.public_story(db_session(), slug)
    except HubError:
        abort(404)
    g.csp_frame_src = EMBED_HOSTS
    canonical_url = _PUBLIC_ORIGIN + url_for("hub_public.public_story_page", slug=story["slug"])
    image = _PUBLIC_ORIGIN + "/static/img/hero-wave.jpg"
    video = next((m for m in story["media"] if m.get("watch_url")), None)
    if video:
        video_id = video["embed"].rsplit("/", 1)[-1]
        image = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
    description = story["summary"] or (story["paragraphs"][0][:240] if story["paragraphs"] else story["title"])
    share = {
        "LinkedIn": "https://www.linkedin.com/sharing/share-offsite/?" + urlencode({"url": canonical_url}),
        "Facebook": "https://www.facebook.com/sharer/sharer.php?" + urlencode({"u": canonical_url}),
        "X": "https://twitter.com/intent/tweet?" + urlencode({"url": canonical_url, "text": story["title"]}),
        "Email": "mailto:?" + urlencode({"subject": story["title"], "body": canonical_url}, quote_via=quote),
    }
    return render_template(
        "hub/public_story.html",
        story=story,
        canonical_url=canonical_url,
        image=image,
        description=description,
        share=share,
    )
