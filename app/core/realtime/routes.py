"""``/api/realtime/*``: tickets for Pulse and a self-ping to check real time works."""

from __future__ import annotations

import time
from typing import Annotated

from flask import Blueprint, g, jsonify
from flask import request as flask_request
from pydantic import Field, StringConstraints

from app.api.routes.auth_routes import limiter
from app.core.db import db_session
from app.core.realtime.events import publish
from app.core.realtime.settings import realtime_settings
from app.core.realtime.tickets import MAX_TOPICS, TicketTooLargeError, mint_ticket
from app.core.realtime.topics import granted_topics, user_topic
from app.core.security.permissions import requires_auth
from app.observability import get_logger
from app.utils.request_validation import InvalidInputError, JsonInput, read_json

logger = get_logger(__name__)

bp = Blueprint("realtime", __name__)

Topic = Annotated[str, StringConstraints(min_length=3, max_length=300)]


class TicketInput(JsonInput):
    topics: Annotated[list[Topic], Field(min_length=1, max_length=MAX_TOPICS)] | None = None


def _user_key() -> str:
    user = getattr(g, "current_user", None)
    return f"realtime-user:{getattr(user, 'id', 'anonymous')}"


def _disabled():
    # 200, not 503: a switched-off kill switch is a normal state, not a server error to alert on.
    return jsonify({"enabled": False}), 200


@bp.route("/api/realtime/ticket", methods=["POST"])
@requires_auth
@limiter.limit("60 per minute", key_func=_user_key)
def issue_ticket():
    """Issue a 60-second, single-use ticket for a Pulse stream.

    The ticket grants the caller's own ``user:`` topic and whatever topics features grant
    them in this organisation. Ask for a subset with ``{"topics": [...]}``; a topic outside
    the grant is refused. ``{"enabled": false}`` when real time is off here.

    Pulse refuses a ticket over 4096 bytes, so none is issued: the full grant is trimmed to the
    topics that fit (your own first) with ``"truncated": true``, and an explicit request that
    can't fit is 413 ``ticket_too_large``.
    """
    settings = realtime_settings()
    if not settings.enabled:
        return _disabled()
    requested = None
    if flask_request.get_data():
        try:
            requested = read_json(TicketInput).topics
        except InvalidInputError as exc:
            return exc.response()
    user = g.current_user
    org_id = g.current_org_id
    allowed = granted_topics(user, org_id)
    if requested is None:
        topics = allowed
    else:
        if any(topic not in allowed for topic in requested):
            logger.warning("realtime_topic_not_granted", user_id=str(user.id), org_id=str(org_id))
            return jsonify({"error": "topic_not_granted"}), 403
        topics = list(dict.fromkeys(requested))
    topics = topics[:MAX_TOPICS]
    truncated = False
    while True:
        try:
            ticket, claims = mint_ticket(settings.secret, user_id=user.id, org_id=org_id, topics=topics)
            break
        except TicketTooLargeError:
            if requested is not None or len(topics) == 1:
                logger.warning(
                    "realtime_ticket_too_large", user_id=str(user.id), org_id=str(org_id), topics=len(topics)
                )
                return jsonify({"error": "ticket_too_large"}), 413
            topics = topics[:-1]  # the grant is ordered: own topic first, providers after
            truncated = True
    if truncated:
        logger.warning("realtime_grant_truncated", user_id=str(user.id), org_id=str(org_id), topics=len(topics))
    body = {
        "enabled": True,
        "url": settings.public_url,
        "ticket": ticket,
        "topics": claims["topics"],
        "expires_at": claims["exp"],
    }
    if truncated:
        body["truncated"] = True
    response = jsonify(body)
    response.headers["Cache-Control"] = "no-store"
    return response, 200


@bp.route("/api/realtime/ping", methods=["POST"])
@requires_auth
@limiter.limit("30 per minute", key_func=_user_key)
def ping():
    """Send a ``pulse.ping`` hint to your own stream, to check real time end to end.

    It carries no ids and goes only to the caller's own ``user:`` topic.
    """
    if not realtime_settings().enabled:
        return jsonify({"enabled": False, "sent": False}), 200
    cursor = str(int(time.time() * 1000))
    publish(user_topic(g.current_user.id), "pulse.ping", cursor=cursor, session=db_session)
    db_session.commit()
    return jsonify({"enabled": True, "sent": True, "cursor": cursor}), 200
