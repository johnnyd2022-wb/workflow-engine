"""Producer stories (HUB-STORIES): Biz-e writes them, the featured business approves (A7, A26)."""

from __future__ import annotations

import re
import secrets
from datetime import timedelta
from urllib.parse import parse_qs, quote, urlsplit

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.core.utils.time import utc_now
from app.features.hub.models import HubBusinessProfile, HubPost, HubStory
from app.features.hub.services.common import (
    ConflictError,
    ForbiddenError,
    InvalidError,
    NotFoundError,
    business_card,
    iso,
    notify,
    parse_id,
)
from app.features.hub.services.liveness import pillar_on_clause, pillar_on_for
from app.features.hub.services.moderation import audit
from app.observability import get_logger

logger = get_logger(__name__)

# The only hosts a story may embed, and the only ones added to frame-src on story pages (A17).
EMBED_HOSTS = (
    "https://www.youtube-nocookie.com",
    "https://player.vimeo.com",
    "https://open.spotify.com",
    "https://embed.podcasts.apple.com",
    "https://w.soundcloud.com",
)
_ID = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


def embed_url(url: str) -> str:
    """Rebuild a safe embed URL from a share link on an allow-listed host; ``InvalidError`` otherwise.

    The output is assembled from the parsed host and media id, never echoed back raw.
    """
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        raise InvalidError("Use a YouTube, Vimeo, Spotify, Apple Podcasts or SoundCloud link.") from None
    host = (parts.hostname or "").lower()
    path = [p for p in parts.path.split("/") if p]
    if parts.scheme != "https":
        raise InvalidError("Media links must start with https://.")
    if host in ("www.youtube.com", "youtube.com", "m.youtube.com"):
        vid = (
            (parse_qs(parts.query).get("v") or [None])[0]
            if path[:1] == ["watch"]
            else (path[1] if len(path) > 1 and path[0] in ("shorts", "embed", "live") else None)
        )
        if vid and _ID.match(vid):
            return f"https://www.youtube-nocookie.com/embed/{vid}"
    elif host == "youtu.be" and path and _ID.match(path[0]):
        return f"https://www.youtube-nocookie.com/embed/{path[0]}"
    elif host in ("vimeo.com", "www.vimeo.com") and path and re.fullmatch(r"[0-9]{1,15}", path[-1]):
        return f"https://player.vimeo.com/video/{path[-1]}"
    elif (
        host == "open.spotify.com"
        and len(path) >= 2
        and path[-2] in ("episode", "show", "track")
        and _ID.match(path[-1])
    ):
        return f"https://open.spotify.com/embed/{path[-2]}/{path[-1]}"
    elif host == "podcasts.apple.com" and path and re.match(r"^id\d{3,15}$", path[-1]):
        episode = (parse_qs(parts.query).get("i") or [None])[0]
        safe_path = "/".join(quote(p, safe="") for p in path)
        query = f"?i={episode}" if episode and episode.isdigit() else ""
        return f"https://embed.podcasts.apple.com/{safe_path}{query}"
    elif host == "soundcloud.com" and len(path) >= 2:
        clean = "https://soundcloud.com/" + "/".join(quote(p, safe="") for p in path[:3])
        return f"https://w.soundcloud.com/player/?url={quote(clean, safe='')}"
    raise InvalidError("Use a YouTube, Vimeo, Spotify, Apple Podcasts or SoundCloud link.")


def clean_media(items: list[dict]) -> list[dict]:
    out = []
    for item in items:
        out.append(
            {
                "kind": item["kind"],
                "title": item.get("title") or None,
                "url": item["url"],
                "embed": embed_url(item["url"]),
            }
        )
    return out


def _slugify(title: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:80] or "story"
    return f"{base}-{secrets.token_hex(3)}"


def _featured(db: Session, business_id) -> HubBusinessProfile:
    profile = db.get(HubBusinessProfile, parse_id(business_id))
    if profile is None:
        raise NotFoundError("Business not found.")
    return profile


def _is_manager_of(viewer, story: HubStory) -> bool:
    return story.org_id == viewer.org_id and viewer.can("hub.manage")


def serialize(db: Session, story: HubStory, viewer=None, *, public: bool = False) -> dict:
    profile = db.query(HubBusinessProfile).filter(HubBusinessProfile.org_id == story.org_id).first()
    card = business_card(profile)
    data = {
        "id": str(story.id),
        "slug": story.slug,
        "title": story.title,
        "summary": story.summary,
        "paragraphs": [p.strip() for p in (story.body or "").split("\n\n") if p.strip()],
        "media": [{"kind": m["kind"], "title": m.get("title"), "embed": m["embed"]} for m in story.media or []],
        "visibility": story.visibility,
        "published_at": iso(story.published_at),
        "business": {"name": card["name"], "initials": card["initials"]} if public and card else card,
    }
    if not public and viewer is not None:
        data["status"] = story.status
        data["can_edit"] = viewer.is_platform_admin
        data["can_approve"] = _is_manager_of(viewer, story) and viewer.speaks_for_business
        if viewer.is_platform_admin or _is_manager_of(viewer, story):
            # The working copy and the featured business's note to Biz-e are between those two only.
            data |= {
                "body": story.body,
                "media_links": [
                    {"kind": m["kind"], "title": m.get("title"), "url": m["url"]} for m in story.media or []
                ],
                "approval_note": story.approval_note,
            }
    return data


def _available(db: Session, story_id) -> HubStory:
    story = db.get(HubStory, parse_id(story_id))
    if story is None or not pillar_on_for(db, story.org_id, "stories"):
        raise NotFoundError("Story not found.")
    return story


def _readable(db: Session, viewer, story_id) -> HubStory:
    story = _available(db, story_id)
    if story.status == "published" or viewer.is_platform_admin or _is_manager_of(viewer, story):
        return story
    raise NotFoundError("Story not found.")


def list_stories(db: Session, viewer) -> dict:
    query = db.query(HubStory).filter(pillar_on_clause(HubStory.org_id, "stories"))
    if not viewer.is_platform_admin:
        visible = HubStory.status == "published"
        if viewer.can("hub.manage"):
            visible = or_(visible, HubStory.org_id == viewer.org_id)
        query = query.filter(visible)
    rows = query.order_by(HubStory.published_at.desc().nullsfirst(), HubStory.created_at.desc()).limit(100).all()
    return {"stories": [serialize(db, s, viewer) for s in rows], "is_admin": viewer.is_platform_admin}


def for_business(db: Session, viewer, org_id) -> list[dict]:
    if not viewer.pillar("stories") or not pillar_on_for(db, org_id, "stories"):
        return []
    rows = (
        db.query(HubStory.id, HubStory.title, HubStory.summary)
        .filter(HubStory.org_id == org_id, HubStory.status == "published")
        .order_by(HubStory.published_at.desc(), HubStory.id.desc())
        .limit(50)
    )
    return [{"id": str(row.id), "title": row.title, "summary": row.summary} for row in rows]


def get(db: Session, viewer, story_id) -> dict:
    return serialize(db, _readable(db, viewer, story_id), viewer)


def _require_admin(viewer) -> None:
    if not viewer.is_platform_admin:
        raise ForbiddenError("Only Hub admins write stories.")


def create(db: Session, viewer, values: dict) -> dict:
    _require_admin(viewer)
    profile = _featured(db, values["business_id"])
    if not pillar_on_for(db, profile.org_id, "stories"):
        raise NotFoundError("Business not found.")
    story = HubStory(
        org_id=profile.org_id,
        slug=_slugify(values["title"]),
        title=values["title"],
        summary=values.get("summary"),
        body=values.get("body"),
        media=clean_media(values.get("media") or []),
        visibility=values.get("visibility") or "members",
        status="draft",
        created_by_user_id=viewer.user.id,
    )
    db.add(story)
    db.flush()
    audit(db, viewer, "story_created", "story", story.id, {"business": profile.id})
    db.commit()
    return serialize(db, story, viewer)


def update(db: Session, viewer, story_id, values: dict) -> dict:
    _require_admin(viewer)
    story = _available(db, story_id)
    if story.status == "withdrawn":
        raise ConflictError("The business withdrew this story. Reopen it as a draft first.")
    if story.status == "awaiting_approval":
        # The business must approve the version it was shown, not one changed under it.
        raise ConflictError("The business is reviewing this story. Wait for their answer before changing it.")
    _lock_revision(db, story)
    for key in ("title", "summary", "body", "visibility"):
        if key in values:
            setattr(story, key, values[key])
    if "media" in values:
        story.media = clean_media(values["media"] or [])
    if story.status in ("approved", "published"):
        # Changed after approval: the business approves the new version before it is seen again.
        story.status = "awaiting_approval"
        story.approved_at = None
        story.approved_by_user_id = None
        _hide_post(db, story)
        _notify_managers(db, viewer, story, f"Biz-e changed the story about you: {story.title}. Please review it.")
    audit(db, viewer, "story_updated", "story", story.id, {})
    db.commit()
    return serialize(db, story, viewer)


def _managers(db: Session, org_id):
    from app.features.hub.services.liveness import managers_of

    return managers_of(db, org_id)


def _notify_managers(db: Session, viewer, story: HubStory, title: str) -> None:
    for member in _managers(db, story.org_id):
        notify(db, member, "story", title, f"/hub/stories/{story.id}", actor=viewer.id)


def request_approval(db: Session, viewer, story_id) -> dict:
    _require_admin(viewer)
    story = _available(db, story_id)
    if story.status not in ("draft", "changes_requested"):
        raise ConflictError("Only a draft can be sent for approval.")
    _lock_revision(db, story)
    story.status = "awaiting_approval"
    _notify_managers(db, viewer, story, f"Biz-e wrote a story about your business: {story.title}. Please review it.")
    audit(db, viewer, "story_sent_for_approval", "story", story.id, {})
    db.commit()
    return serialize(db, story, viewer)


def _require_featured_manager(db: Session, viewer, story_id) -> HubStory:
    story = _available(db, story_id)
    if story.org_id != viewer.org_id:
        raise NotFoundError("Story not found.")
    if not viewer.can("hub.manage"):
        raise ForbiddenError("Your role can't approve stories for your business.")
    if not viewer.speaks_for_business:
        raise ForbiddenError("People with an access end date can't approve stories for the business.")
    return story


def decide(db: Session, viewer, story_id, *, approve: bool, note: str | None) -> dict:
    story = _require_featured_manager(db, viewer, story_id)
    if story.status != "awaiting_approval":
        raise ConflictError("This story isn't waiting for approval.")
    _lock_revision(db, story)
    story.status = "approved" if approve else "changes_requested"
    story.approval_note = note
    if approve:
        story.approved_by_user_id = viewer.user.id
        story.approved_at = utc_now()
    audit(db, viewer, "story_approved" if approve else "story_changes_requested", "story", story.id, {}, note)
    db.commit()
    return serialize(db, story, viewer)


def withdraw(db: Session, viewer, story_id, note: str | None) -> dict:
    story = _available(db, story_id) if viewer.is_platform_admin else _require_featured_manager(db, viewer, story_id)
    _lock_revision(db, story)
    story.status = "withdrawn"
    story.approval_note = note
    _hide_post(db, story)
    audit(db, viewer, "story_withdrawn", "story", story.id, {}, note)
    db.commit()
    return serialize(db, story, viewer)


def reopen(db: Session, viewer, story_id) -> dict:
    _require_admin(viewer)
    story = _available(db, story_id)
    if story.status != "withdrawn":
        raise NotFoundError("Story not found.")
    _lock_revision(db, story)
    story.status = "draft"
    story.approved_at = story.approved_by_user_id = None
    audit(db, viewer, "story_reopened", "story", story.id, {})
    db.commit()
    return serialize(db, story, viewer)


def publish(db: Session, viewer, story_id) -> dict:
    _require_admin(viewer)
    story = _available(db, story_id)
    if story.status != "approved":
        raise ConflictError("The featured business must approve this story before it is published.")
    _lock_revision(db, story)
    story.status = "published"
    story.published_at = story.published_at or utc_now()
    existing = db.query(HubPost).filter(HubPost.story_id == story.id).first()
    if existing is None:
        db.add(
            HubPost(
                org_id=viewer.org_id,
                author_id=viewer.id,
                kind="story",
                body=story.summary or story.title,
                story_id=story.id,
            )
        )
    else:
        existing.body = story.summary or story.title
        existing.removed_at = None
    audit(db, viewer, "story_published", "story", story.id, {"visibility": story.visibility})
    db.commit()
    logger.info("hub.story_published", story_id=str(story.id), visibility=story.visibility)
    return serialize(db, story, viewer)


def _lock_revision(db: Session, story: HubStory) -> None:
    """Lock the story and ensure consent still applies to the revision this request read."""
    revision = story.updated_at
    status = story.status
    db.refresh(story, with_for_update=True)
    if story.updated_at != revision or story.status != status:
        raise ConflictError("This story changed. Reload it and try again.")
    story.updated_at = max(utc_now(), revision + timedelta(microseconds=1))


def _hide_post(db: Session, story: HubStory) -> None:
    db.query(HubPost).filter(HubPost.story_id == story.id, HubPost.removed_at.is_(None)).update(
        {HubPost.removed_at: utc_now()}, synchronize_session=False
    )


def public_story(db: Session, slug: str) -> dict:
    story = db.query(HubStory).filter(HubStory.slug == slug).first()
    if (
        story is None
        or story.status != "published"
        or story.visibility != "public"
        or not pillar_on_for(db, story.org_id, "stories")
    ):
        raise NotFoundError("Story not found.")
    data = serialize(db, story, public=True)
    for media, source in zip(data["media"], story.media or [], strict=True):
        if media["embed"].startswith("https://www.youtube-nocookie.com/embed/"):
            media["watch_url"] = source["url"]
    return data | {
        "offers_enabled": pillar_on_for(db, story.org_id, "offers"),
        "dms_enabled": pillar_on_for(db, story.org_id, "dms"),
    }
