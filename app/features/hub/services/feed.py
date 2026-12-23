"""The newsfeed (HUB-FEED): chronological posts, comments and reactions."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.core.utils.time import utc_now
from app.features.hub.models import (
    HubAnonymousBlock,
    HubComment,
    HubGroup,
    HubGroupMember,
    HubMember,
    HubOffer,
    HubPost,
    HubReaction,
)
from app.features.hub.models.feed import REACTION_KINDS
from app.features.hub.services.common import (
    ForbiddenError,
    InvalidError,
    NotFoundError,
    blocked_ids,
    cards_for,
    iso,
    notify,
    parse_id,
)
from app.features.hub.services.liveness import pillar_on_clause, pillar_on_for, pillar_switch_clause
from app.features.hub.services.membership import Viewer
from app.observability import get_logger

logger = get_logger(__name__)


def _anonymous_visibility(viewer: Viewer, model):
    concealed = (
        select(HubAnonymousBlock.author_id)
        .where(
            HubAnonymousBlock.blocker_id == viewer.id,
            HubAnonymousBlock.author_id == model.author_id,
        )
        .exists()
    )
    return or_(model.anonymous.is_(False), ~concealed)


def _author_fields(row, cards: dict) -> dict:
    if row.anonymous:
        return {"anonymous": True, "author": {"name": "Anonymous member"}, "created_at": None}
    return {"anonymous": False, "author": cards[row.author_id], "created_at": iso(row.created_at)}


def _allow_anonymous(viewer: Viewer, anonymous: bool) -> None:
    if anonymous and not viewer.pillar("anonymous"):
        raise NotFoundError("Anonymous posting is switched off.")


def _visible_posts(db: Session, viewer: Viewer, query, *, include_concealed: bool = False):
    """Posts this viewer may see: not removed, not from a blocked member, from an org whose feed is
    on, and outside groups unless the viewer is in the group (A23, AC17, AC22)."""
    hidden = blocked_ids(db, viewer.id)
    # Ordinary historical posts survive their author's departure, with a former-member card (AC4).
    query = query.filter(
        HubPost.removed_at.is_(None),
        or_(
            and_(HubPost.kind.notin_(("offer", "story")), pillar_switch_clause(HubPost.org_id, "feed")),
            pillar_on_clause(HubPost.org_id, "feed"),
        ),
    )
    if hidden:
        query = query.filter(HubPost.author_id.notin_(hidden))
    if not include_concealed:
        query = query.filter(_anonymous_visibility(viewer, HubPost))
    if not viewer.pillar("offers"):
        query = query.filter(HubPost.kind != "offer")
    else:
        query = query.filter(or_(HubPost.offer_id.is_(None), HubPost.offer_id.in_(_visible_offer_ids())))
    if not viewer.pillar("stories"):
        query = query.filter(HubPost.kind != "story")
    else:
        # A story post follows its story: gone when the featured business switches stories off,
        # leaves Hub, or withdraws the story (the post is authored by biz-e, so its own org can't say).
        from app.features.hub.models import HubStory

        live_stories = select(HubStory.id).where(
            HubStory.status == "published", pillar_on_clause(HubStory.org_id, "stories")
        )
        query = query.filter(or_(HubPost.story_id.is_(None), HubPost.story_id.in_(live_stories)))
    return query


def _visible_offer_ids():
    from app.features.hub.services.offers import _visible_to_members

    return _visible_to_members(select(HubOffer.id), utc_now())


def _my_groups(db: Session, viewer: Viewer):
    return db.query(HubGroupMember.group_id).filter(HubGroupMember.member_id == viewer.id)


def serialize_posts(db: Session, viewer: Viewer, posts: list) -> list[dict]:
    if not posts:
        return []
    ids = [p.id for p in posts]
    hidden = blocked_ids(db, viewer.id)
    comment_q = db.query(HubComment.post_id, func.count(HubComment.id)).filter(
        HubComment.post_id.in_(ids),
        HubComment.removed_at.is_(None),
        pillar_on_clause(HubComment.org_id, "feed"),
        _anonymous_visibility(viewer, HubComment),
    )
    reaction_q = db.query(HubReaction.post_id, HubReaction.kind, HubReaction.member_id).filter(
        HubReaction.post_id.in_(ids)
    )
    if hidden:  # never NOT IN (NULL): that matches nothing
        comment_q = comment_q.filter(HubComment.author_id.notin_(hidden))
        reaction_q = reaction_q.filter(HubReaction.member_id.notin_(hidden))
    counts = dict(comment_q.group_by(HubComment.post_id).all())
    reactions: dict = {}
    mine: dict = {}
    for post_id, kind, member_id in reaction_q.all():
        reactions.setdefault(post_id, {k: 0 for k in REACTION_KINDS})[kind] += 1
        if member_id == viewer.id:
            mine.setdefault(post_id, []).append(kind)
    cards = cards_for(db, {p.author_id for p in posts if not p.anonymous})
    offers = {}
    offer_ids = {p.offer_id for p in posts if p.offer_id}
    if offer_ids and viewer.pillar("offers"):
        from app.features.hub import core_bridge
        from app.features.hub.services.offers import state_of

        linked = db.query(HubOffer).filter(HubOffer.id.in_(offer_ids)).all()
        live = core_bridge.listings(db, linked)

        offers = {
            o.id: {
                "id": str(o.id),
                "title": o.title,
                "price": str(o.price),
                "currency": o.currency,
                "state": state_of(o, listing=live.get(o.id)),
            }
            for o in linked
        }
    groups = {}
    group_ids = {p.group_id for p in posts if p.group_id}
    if group_ids and viewer.pillar("groups"):
        groups = {
            g.id: {"id": str(g.id), "name": g.name} for g in db.query(HubGroup).filter(HubGroup.id.in_(group_ids))
        }
    return [
        {
            "id": str(p.id),
            "kind": p.kind,
            "body": p.body,
            **_author_fields(p, cards),
            "mine": p.author_id == viewer.id,
            "group": groups.get(p.group_id),
            "offer": offers.get(p.offer_id),
            "story_id": str(p.story_id) if p.story_id and viewer.pillar("stories") else None,
            "comment_count": counts.get(p.id, 0),
            "reactions": reactions.get(p.id, {k: 0 for k in REACTION_KINDS}),
            "my_reactions": mine.get(p.id, []),
            "edited": p.edited_at is not None,
        }
        for p in posts
    ]


def feed(db: Session, viewer: Viewer, *, after=None, group_id=None, limit=20) -> dict:
    query = _visible_posts(db, viewer, db.query(HubPost))
    if group_id is not None:
        from app.features.hub.services import groups as groups_service

        group = groups_service.readable_group(db, viewer, group_id)
        query = query.filter(HubPost.group_id == group.id)
    elif viewer.pillar("groups"):
        query = query.filter(or_(HubPost.group_id.is_(None), HubPost.group_id.in_(_my_groups(db, viewer))))
    else:
        query = query.filter(HubPost.group_id.is_(None))
    if after:
        # The opaque post ID never publishes the internal timestamp of anonymous content.
        try:
            anchor_id = UUID(after)
        except ValueError:
            raise InvalidError("That page link isn't valid.") from None
        anchor = query.with_entities(HubPost.created_at, HubPost.id).filter(HubPost.id == anchor_id).first()
        if anchor is None:
            return {"posts": [], "next": None}
        query = query.filter(
            or_(
                HubPost.created_at < anchor.created_at,
                and_(HubPost.created_at == anchor.created_at, HubPost.id < anchor.id),
            )
        )
    rows = query.order_by(HubPost.created_at.desc(), HubPost.id.desc()).limit(limit + 1).all()
    page = rows[:limit]
    return {
        "posts": serialize_posts(db, viewer, page),
        "next": str(page[-1].id) if len(rows) > limit else None,
    }


def _readable_post(
    db: Session, viewer: Viewer, post_id, *, for_interaction: bool = False, include_concealed: bool = False
) -> HubPost:
    post_id = parse_id(post_id)
    post = _visible_posts(
        db, viewer, db.query(HubPost).filter(HubPost.id == post_id), include_concealed=include_concealed
    ).first()
    if post is None or (for_interaction and not pillar_on_for(db, post.org_id, "feed")):
        raise NotFoundError("Post not found.")
    if post.group_id is not None:
        from app.features.hub.services import groups as groups_service

        if not viewer.pillar("groups"):
            raise NotFoundError("Post not found.")
        groups_service.readable_group(db, viewer, post.group_id)
    return post


def get_post(db: Session, viewer: Viewer, post_id) -> dict:
    return serialize_posts(db, viewer, [_readable_post(db, viewer, post_id)])[0]


def create_post(
    db: Session, viewer: Viewer, *, kind: str, body: str, offer_id=None, group_id=None, anonymous: bool = False
) -> dict:
    _allow_anonymous(viewer, anonymous)
    if anonymous and kind == "offer":
        raise InvalidError("An offer post can't be anonymous.")
    offer = None
    if kind == "offer":
        if not viewer.pillar("offers"):
            raise InvalidError("Offers are switched off.")
        if offer_id is None:
            raise InvalidError("Choose which of your offers this post is about.")
        from app.features.hub.services.offers import live_offer_of_viewer

        offer = live_offer_of_viewer(db, viewer, offer_id)
    elif offer_id is not None:
        raise InvalidError("Only an offer post links an offer.")
    group = None
    if group_id is not None:
        from app.features.hub.services import groups as groups_service

        if not viewer.pillar("groups"):
            raise NotFoundError("Group not found.")
        group = groups_service.readable_group(db, viewer, group_id)
        if group.status != "active" or not groups_service.is_member(db, viewer, group.id):
            raise ForbiddenError("Join the group to post in it.")
    post = HubPost(
        org_id=viewer.org_id,
        author_id=viewer.id,
        anonymous=anonymous,
        kind=kind,
        body=body,
        offer_id=offer.id if offer else None,
        group_id=group.id if group else None,
    )
    db.add(post)
    db.commit()
    logger.info("hub.post_created", post_id=str(post.id), kind=kind, group=bool(group))
    return serialize_posts(db, viewer, [post])[0]


def _own_post(db: Session, viewer: Viewer, post_id) -> HubPost:
    post = db.get(HubPost, parse_id(post_id))
    if post is None or post.removed_at is not None or post.author_id != viewer.id:
        raise NotFoundError("Post not found.")
    return post


def edit_post(db: Session, viewer: Viewer, post_id, body: str) -> dict:
    post = _own_post(db, viewer, post_id)
    if post.kind == "story":
        raise ForbiddenError("Story posts follow their story.")
    post.body = body
    post.edited_at = utc_now()
    db.commit()
    return serialize_posts(db, viewer, [post])[0]


def delete_post(db: Session, viewer: Viewer, post_id) -> None:
    post = _own_post(db, viewer, post_id)
    post.removed_at = utc_now()
    post.removed_by = viewer.user.id
    db.commit()
    logger.info("hub.post_deleted", post_id=str(post.id))


def toggle_reaction(db: Session, viewer: Viewer, post_id, kind: str) -> dict:
    post = _readable_post(db, viewer, post_id, for_interaction=True)
    existing = (
        db.query(HubReaction)
        .filter(HubReaction.post_id == post.id, HubReaction.member_id == viewer.id, HubReaction.kind == kind)
        .first()
    )
    if existing:
        db.delete(existing)
    else:
        db.add(HubReaction(org_id=viewer.org_id, post_id=post.id, member_id=viewer.id, kind=kind))
        if post.author_id != viewer.id:
            _notify_author(db, viewer, post, "reaction", f"{viewer.member.display_name} reacted to your post")
    db.commit()
    return serialize_posts(db, viewer, [post])[0]


def _notify_author(db: Session, viewer: Viewer, post: HubPost, kind: str, title: str) -> None:
    from app.features.hub.services.common import is_blocked_between

    author = db.get(HubMember, post.author_id)
    if author is not None and not is_blocked_between(db, viewer.id, author.id):
        notify(db, author, kind, title, f"/hub/posts/{post.id}", actor=viewer.id)


def _visible_comments(db: Session, viewer: Viewer, query, *, include_concealed: bool = False):
    query = query.filter(HubComment.removed_at.is_(None), pillar_on_clause(HubComment.org_id, "feed"))
    hidden = blocked_ids(db, viewer.id)
    if hidden:
        query = query.filter(HubComment.author_id.notin_(hidden))
    if not include_concealed:
        query = query.filter(_anonymous_visibility(viewer, HubComment))
    return query


def readable_comment(db: Session, viewer: Viewer, comment_id, *, include_concealed: bool = False) -> HubComment:
    query = db.query(HubComment).filter(HubComment.id == parse_id(comment_id))
    comment = _visible_comments(db, viewer, query, include_concealed=include_concealed).first()
    if comment is None:
        raise NotFoundError("Comment not found.")
    _readable_post(db, viewer, comment.post_id, include_concealed=include_concealed)
    return comment


def _serialize_comment(comment: HubComment, viewer: Viewer, cards: dict) -> dict:
    return {
        "id": str(comment.id),
        "body": comment.body,
        **_author_fields(comment, cards),
        "mine": comment.author_id == viewer.id,
        "edited": comment.edited_at is not None,
    }


def list_comments(db: Session, viewer: Viewer, post_id) -> dict:
    post = _readable_post(db, viewer, post_id)
    query = db.query(HubComment).filter(HubComment.post_id == post.id)
    rows = _visible_comments(db, viewer, query).order_by(HubComment.created_at.asc()).limit(500).all()
    cards = cards_for(db, {c.author_id for c in rows if not c.anonymous})
    return {"comments": [_serialize_comment(c, viewer, cards) for c in rows]}


def add_comment(db: Session, viewer: Viewer, post_id, body: str, *, anonymous: bool = False) -> dict:
    _allow_anonymous(viewer, anonymous)
    post = _readable_post(db, viewer, post_id, for_interaction=True)
    comment = HubComment(org_id=viewer.org_id, post_id=post.id, author_id=viewer.id, body=body, anonymous=anonymous)
    db.add(comment)
    # A notification would reveal the anonymous author's identity or when they posted.
    if not anonymous and post.author_id != viewer.id:
        _notify_author(db, viewer, post, "comment", f"{viewer.member.display_name} commented on your post")
    db.commit()
    logger.info("hub.comment_created", comment_id=str(comment.id), post_id=str(post.id))
    return _serialize_comment(comment, viewer, {} if anonymous else cards_for(db, {viewer.id}))


def _own_comment(db: Session, viewer: Viewer, comment_id) -> HubComment:
    comment = db.get(HubComment, parse_id(comment_id))
    if comment is None or comment.removed_at is not None or comment.author_id != viewer.id:
        raise NotFoundError("Comment not found.")
    return comment


def edit_comment(db: Session, viewer: Viewer, comment_id, body: str) -> dict:
    comment = _own_comment(db, viewer, comment_id)
    comment.body = body
    comment.edited_at = utc_now()
    db.commit()
    return {"id": str(comment.id), "body": comment.body, "edited": True}


def delete_comment(db: Session, viewer: Viewer, comment_id) -> None:
    comment = _own_comment(db, viewer, comment_id)
    comment.removed_at = utc_now()
    comment.removed_by = viewer.user.id
    db.commit()
