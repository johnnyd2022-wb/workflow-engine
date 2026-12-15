"""Producer Hub JSON API (``/api/hub/*``). Thin: parse, call the service, answer.

Every route: ``@requires_auth``, the ``hub_api.*`` policy rule (``hub.access``), the live
membership gate (``gate.hub_before_request``), CSRF on writes (Flask-WTF, app-wide), and a typed
body (``payloads``). Pillar routes 404 when their switch is off.
"""

from __future__ import annotations

from flask import Blueprint, Response, jsonify

from app.api.routes.auth_routes import limiter
from app.core.db import db_session
from app.core.security.permissions import requires_auth
from app.features.hub.routes import gate
from app.features.hub.routes import payloads as p
from app.features.hub.routes.gate import pillar, rate_key, viewer
from app.features.hub.services import events, feed, groups, messages, moderation, offers, profiles, stories, updates
from app.features.hub.services.common import InvalidError
from app.utils.request_validation import query_int, query_text, read_json

hub_api = Blueprint("hub_api", __name__, url_prefix="/api/hub")
gate.install(hub_api)


@hub_api.record_once
def _register_topics(state):
    from app.core.realtime import register_topic_provider
    from app.features.hub.services.topics import hub_topics

    register_topic_provider(hub_topics)


LIMIT_POST = "30 per hour"
LIMIT_COMMENT = "60 per hour"
LIMIT_DM = "60 per hour"
LIMIT_REPORT = "20 per hour"
LIMIT_ORDER = "20 per hour"
LIMIT_PROPOSAL = "5 per day"


def _db():
    return db_session()


def _choice(name: str, allowed: tuple[str, ...], default: str | None = None) -> str | None:
    value = query_text(name, default=default or "", max_length=40) or default
    if value is not None and value not in allowed:
        raise InvalidError(f"{name} must be one of: {', '.join(allowed)}.")
    return value


def _cursor() -> str | None:
    return query_text("after", max_length=200) or None


# --- me, profiles, directory ----------------------------------------------------------------------


@hub_api.route("/me", methods=["GET"])
@requires_auth
def get_me():
    """Your Hub profile, what you may do, and which Hub pillars are switched on."""
    return jsonify(profiles.me(_db(), viewer()))


@hub_api.route("/me", methods=["PATCH"])
@requires_auth
def update_me():
    """Change your Hub display name, job title or bio."""
    data = read_json(p.MemberProfileInput, validation_status=422).model_dump(exclude_unset=True)
    return jsonify(profiles.update_me(_db(), viewer(), data))


@hub_api.route("/me/notification-preferences", methods=["PUT"])
@requires_auth
def update_notification_preferences():
    """Choose which kinds of Hub notification you get."""
    data = read_json(p.NotificationPrefsInput)
    return jsonify(profiles.update_prefs(_db(), viewer(), dict(data.prefs)))


@hub_api.route("/members", methods=["GET"])
@requires_auth
def list_members():
    """The member directory: live members of businesses in Hub, searchable."""
    q = query_text("q", max_length=80) or None
    page = query_int("page", default=1, minimum=1, maximum=1000)
    return jsonify(profiles.directory(_db(), viewer(), q=q, page=page))


@hub_api.route("/members/<member_id>", methods=["GET"])
@requires_auth
def get_member(member_id):
    """One member's Hub profile."""
    return jsonify(profiles.get_member(_db(), viewer(), member_id))


@hub_api.route("/businesses", methods=["GET"])
@requires_auth
def list_businesses():
    """Businesses in Hub."""
    return jsonify(profiles.businesses(_db(), viewer()))


@hub_api.route("/businesses/<business_id>", methods=["GET"])
@requires_auth
def get_business(business_id):
    """A business's Hub profile and its members."""
    return jsonify(profiles.get_business(_db(), viewer(), business_id))


@hub_api.route("/business", methods=["GET"])
@requires_auth
def get_my_business():
    """Your own business's Hub profile."""
    return jsonify(profiles.my_business(_db(), viewer()))


@hub_api.route("/business", methods=["PATCH"])
@requires_auth
def update_my_business():
    """Edit your business's Hub profile (needs hub.manage)."""
    data = read_json(p.BusinessProfileInput).model_dump(exclude_unset=True)
    return jsonify(profiles.update_business(_db(), viewer(), data))


@hub_api.route("/business/members", methods=["GET"])
@requires_auth
def list_business_members():
    """Your business's people in Hub and their Hub access (needs hub.manage and users.manage)."""
    return jsonify(profiles.org_members(_db(), viewer()))


@hub_api.route("/business/members/<member_id>/suspension", methods=["PUT"])
@requires_auth
def set_business_member_suspension(member_id):
    """Suspend or restore a colleague's Hub access (needs hub.manage and users.manage)."""
    data = read_json(p.SuspendInput)
    return jsonify(profiles.set_org_suspension(_db(), viewer(), member_id, suspended=data.suspended))


# --- notifications ------------------------------------------------------------------------------


@hub_api.route("/notifications", methods=["GET"])
@requires_auth
def list_notifications():
    """Your Hub notifications, newest first."""
    return jsonify(profiles.notifications(_db(), viewer()))


@hub_api.route("/updates", methods=["GET"])
@requires_auth
def get_updates():
    """Poll for new messages and unread counts across Hub."""
    return jsonify(updates.poll(_db(), viewer(), since=query_text("since", max_length=200) or None))


@hub_api.route("/unread", methods=["GET"])
@requires_auth
def get_unread():
    """Unread notification and message counts (polled while a Hub page is open)."""
    return jsonify(profiles.unread_counts(_db(), viewer()))


@hub_api.route("/notifications/read", methods=["POST"])
@requires_auth
def mark_notifications_read():
    """Mark all your Hub notifications read."""
    return jsonify(profiles.mark_read(_db(), viewer()))


@hub_api.route("/notifications/<notification_id>/read", methods=["POST"])
@requires_auth
def mark_notification_read(notification_id):
    """Mark one Hub notification read."""
    return jsonify(profiles.mark_read(_db(), viewer(), notification_id))


# --- offers -------------------------------------------------------------------------------------


@hub_api.route("/offer-products", methods=["GET"])
@requires_auth
@pillar("offers")
def offer_products():
    """Choose a finished product for your own offer."""
    return jsonify(products=offers.products(_db(), viewer()))


@hub_api.route("/offers/<offer_id>/image", methods=["GET"])
@requires_auth
@pillar("offers")
def offer_image(offer_id):
    """Member-only image of a visible linked offer."""
    return Response(
        offers.image(_db(), viewer(), offer_id),
        mimetype="image/webp",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@hub_api.route("/offers", methods=["GET"])
@requires_auth
@pillar("offers")
def list_offers():
    """Member offers: live offers from other businesses, or your own (mine=1), newest first."""
    from app.features.hub.models.offers import OFFER_KINDS

    return jsonify(
        offers.browse(
            _db(),
            viewer(),
            kind=_choice("kind", OFFER_KINDS),
            business=query_text("business", max_length=40) or None,
            q=query_text("q", max_length=80) or None,
            mine=query_text("mine", max_length=1) == "1",
            after=_cursor(),
        )
    )


@hub_api.route("/offers", methods=["POST"])
@requires_auth
@pillar("offers")
def create_offer():
    """Publish a member offer for your business (needs hub.publish)."""
    data = read_json(p.OfferInput).model_dump()
    return jsonify(offers.create(_db(), viewer(), data)), 201


@hub_api.route("/offers/<offer_id>", methods=["GET"])
@requires_auth
@pillar("offers")
def get_offer(offer_id):
    """One member offer."""
    return jsonify(offers.get(_db(), viewer(), offer_id))


@hub_api.route("/offers/<offer_id>", methods=["PATCH"])
@requires_auth
@pillar("offers")
def update_offer(offer_id):
    """Edit one of your business's offers."""
    data = read_json(p.OfferUpdateInput).model_dump(exclude_unset=True)
    return jsonify(offers.update(_db(), viewer(), offer_id, data))


@hub_api.route("/offers/<offer_id>/status", methods=["PUT"])
@requires_auth
@pillar("offers")
def set_offer_status(offer_id):
    """List, withdraw or return an offer to draft."""
    data = read_json(p.OfferStatusInput)
    return jsonify(offers.set_status(_db(), viewer(), offer_id, data.status))


@hub_api.route("/offers/<offer_id>/order-requests", methods=["POST"])
@requires_auth
@pillar("offers")
@limiter.limit(LIMIT_ORDER, key_func=rate_key)
def create_order_request(offer_id):
    """Ask the producer to fill an order; they're notified in Hub."""
    data = read_json(p.OrderRequestInput)
    return jsonify(offers.request_order(_db(), viewer(), offer_id, data.quantity, data.message)), 201


@hub_api.route("/order-requests", methods=["GET"])
@requires_auth
@pillar("offers")
def list_order_requests():
    """Order requests you sent (side=sent) or your business received (side=received)."""
    side = _choice("side", ("sent", "received"), "sent")
    return jsonify(offers.list_requests(_db(), viewer(), side=side))


@hub_api.route("/order-requests/<request_id>", methods=["PATCH"])
@requires_auth
@pillar("offers")
def update_order_request(request_id):
    """Accept, decline or mark fulfilled an order request your business received."""
    data = read_json(p.OrderRequestUpdateInput)
    return jsonify(offers.update_request(_db(), viewer(), request_id, data.status, data.note))


# --- feed ---------------------------------------------------------------------------------------


@hub_api.route("/feed", methods=["GET"])
@requires_auth
@pillar("feed")
def get_feed():
    """The newsfeed, newest first."""
    return jsonify(feed.feed(_db(), viewer(), after=_cursor()))


@hub_api.route("/posts", methods=["POST"])
@requires_auth
@pillar("feed")
@limiter.limit(LIMIT_POST, key_func=rate_key)
def create_post():
    """Post an update, launch, question or offer to the feed (or to a group you're in)."""
    data = read_json(p.PostInput)
    post = feed.create_post(
        _db(),
        viewer(),
        kind=data.kind,
        body=data.body,
        offer_id=data.offer_id,
        group_id=data.group_id,
        anonymous=data.anonymous,
    )
    return jsonify(post), 201


@hub_api.route("/posts/<post_id>", methods=["GET"])
@requires_auth
@pillar("feed")
def get_post(post_id):
    """One post."""
    return jsonify(feed.get_post(_db(), viewer(), post_id))


@hub_api.route("/posts/<post_id>", methods=["PATCH"])
@requires_auth
@pillar("feed")
def update_post(post_id):
    """Edit your own post."""
    return jsonify(feed.edit_post(_db(), viewer(), post_id, read_json(p.PostEditInput).body))


@hub_api.route("/posts/<post_id>", methods=["DELETE"])
@requires_auth
@pillar("feed")
def delete_post(post_id):
    """Delete your own post."""
    feed.delete_post(_db(), viewer(), post_id)
    return jsonify({"deleted": True})


@hub_api.route("/posts/<post_id>/reactions", methods=["POST"])
@requires_auth
@pillar("feed")
@limiter.limit(LIMIT_COMMENT, key_func=rate_key)
def toggle_post_reaction(post_id):
    """Add or remove your reaction on a post."""
    return jsonify(feed.toggle_reaction(_db(), viewer(), post_id, read_json(p.ReactionInput).kind))


@hub_api.route("/posts/<post_id>/comments", methods=["GET"])
@requires_auth
@pillar("feed")
def list_post_comments(post_id):
    """Comments on a post, oldest first."""
    return jsonify(feed.list_comments(_db(), viewer(), post_id))


@hub_api.route("/posts/<post_id>/comments", methods=["POST"])
@requires_auth
@pillar("feed")
@limiter.limit(LIMIT_COMMENT, key_func=rate_key)
def create_post_comment(post_id):
    """Comment on a post."""
    data = read_json(p.CommentCreateInput)
    return jsonify(feed.add_comment(_db(), viewer(), post_id, data.body, anonymous=data.anonymous)), 201


@hub_api.route("/comments/<comment_id>", methods=["PATCH"])
@requires_auth
@pillar("feed")
def update_comment(comment_id):
    """Edit your own comment."""
    return jsonify(feed.edit_comment(_db(), viewer(), comment_id, read_json(p.CommentInput).body))


@hub_api.route("/comments/<comment_id>", methods=["DELETE"])
@requires_auth
@pillar("feed")
def delete_comment(comment_id):
    """Delete your own comment."""
    feed.delete_comment(_db(), viewer(), comment_id)
    return jsonify({"deleted": True})


# --- messages -----------------------------------------------------------------------------------


@hub_api.route("/conversations", methods=["GET"])
@requires_auth
@pillar("dms")
def list_conversations():
    """Your conversations, most recent first, with unread counts."""
    return jsonify(messages.inbox(_db(), viewer()))


@hub_api.route("/conversations", methods=["POST"])
@requires_auth
@pillar("dms")
@limiter.limit(LIMIT_DM, key_func=rate_key)
def start_conversation():
    """Open (or reopen) a conversation with another member."""
    data = read_json(p.StartConversationInput)
    return jsonify(messages.start(_db(), viewer(), data.member_id)), 201


@hub_api.route("/conversations/<conversation_id>", methods=["GET"])
@requires_auth
@pillar("dms")
def get_conversation(conversation_id):
    """Page through a conversation, starting with the newest messages."""
    return jsonify(messages.messages(_db(), viewer(), conversation_id, after=_cursor()))


@hub_api.route("/conversations/<conversation_id>/read", methods=["PUT"])
@requires_auth
@pillar("dms")
def mark_conversation_read(conversation_id):
    """Acknowledge the last message shown by a live conversation."""
    data = read_json(p.MessageReadInput)
    return jsonify(messages.mark_read(_db(), viewer(), conversation_id, data.message_id))


@hub_api.route("/conversations/<conversation_id>/messages", methods=["POST"])
@requires_auth
@pillar("dms")
@limiter.limit(LIMIT_DM, key_func=rate_key)
def send_message(conversation_id):
    """Send a message in one of your conversations."""
    body = read_json(p.MessageInput).body
    return jsonify(messages.send(_db(), viewer(), conversation_id, body)), 201


# --- groups -------------------------------------------------------------------------------------


@hub_api.route("/groups", methods=["GET"])
@requires_auth
@pillar("groups")
def list_groups():
    """Active groups, or proposals (status=proposed: yours, or all for a Hub admin)."""
    return jsonify(groups.list_groups(_db(), viewer(), status=_choice("status", ("active", "proposed"), "active")))


@hub_api.route("/groups", methods=["POST"])
@requires_auth
@pillar("groups")
@limiter.limit(LIMIT_PROPOSAL, key_func=rate_key)
def create_group():
    """Propose a group (a Hub admin's group is active at once)."""
    data = read_json(p.GroupInput)
    return jsonify(
        groups.create(_db(), viewer(), name=data.name, category=data.category, description=data.description)
    ), 201


@hub_api.route("/groups/mine", methods=["GET"])
@requires_auth
@pillar("groups")
def list_my_groups():
    """Groups you belong to (for the post and event pickers)."""
    return jsonify({"groups": groups.options_for_viewer(_db(), viewer())})


@hub_api.route("/groups/<group_id>", methods=["GET"])
@requires_auth
@pillar("groups")
def get_group(group_id):
    """One group and some of its members."""
    return jsonify(groups.get(_db(), viewer(), group_id))


@hub_api.route("/groups/<group_id>/posts", methods=["GET"])
@requires_auth
@pillar("groups")
def list_group_posts(group_id):
    """Posts in a group, newest first."""
    if not viewer().pillar("feed"):
        return jsonify({"posts": [], "next": None})
    return jsonify(feed.feed(_db(), viewer(), group_id=group_id, after=_cursor()))


@hub_api.route("/groups/<group_id>/decision", methods=["POST"])
@requires_auth
@pillar("groups")
def decide_group(group_id):
    """Approve or reject a proposed group (Hub admins)."""
    data = read_json(p.GroupDecisionInput)
    return jsonify(groups.decide(_db(), viewer(), group_id, approve=data.approve, note=data.note))


@hub_api.route("/groups/<group_id>/archive", methods=["POST"])
@requires_auth
@pillar("groups")
def archive_group(group_id):
    """Archive a group (Hub admins)."""
    return jsonify(groups.archive(_db(), viewer(), group_id))


@hub_api.route("/groups/<group_id>/membership", methods=["PUT"])
@requires_auth
@pillar("groups")
def join_group(group_id):
    """Join a group."""
    return jsonify(groups.join(_db(), viewer(), group_id))


@hub_api.route("/groups/<group_id>/membership", methods=["DELETE"])
@requires_auth
@pillar("groups")
def leave_group(group_id):
    """Leave a group."""
    return jsonify(groups.leave(_db(), viewer(), group_id))


# --- events -------------------------------------------------------------------------------------


@hub_api.route("/events", methods=["GET"])
@requires_auth
@pillar("events")
def list_events():
    """Upcoming meetups and events, soonest first."""
    return jsonify(events.upcoming(_db(), viewer(), include_past=query_text("past", max_length=1) == "1"))


@hub_api.route("/events", methods=["POST"])
@requires_auth
@pillar("events")
@limiter.limit(LIMIT_POST, key_func=rate_key)
def create_event():
    """Create a meetup or event."""
    data = read_json(p.EventInput).model_dump()
    return jsonify(events.create(_db(), viewer(), data)), 201


@hub_api.route("/events/<event_id>", methods=["GET"])
@requires_auth
@pillar("events")
def get_event(event_id):
    """One event, with who's going."""
    return jsonify(events.get(_db(), viewer(), event_id))


@hub_api.route("/events/<event_id>", methods=["PATCH"])
@requires_auth
@pillar("events")
def update_event(event_id):
    """Edit an event you host."""
    data = read_json(p.EventUpdateInput).model_dump(exclude_unset=True)
    return jsonify(events.update(_db(), viewer(), event_id, data))


@hub_api.route("/events/<event_id>/cancel", methods=["POST"])
@requires_auth
@pillar("events")
def cancel_event(event_id):
    """Cancel an event you host."""
    return jsonify(events.cancel(_db(), viewer(), event_id))


@hub_api.route("/events/<event_id>/rsvp", methods=["PUT"])
@requires_auth
@pillar("events")
def rsvp_event(event_id):
    """RSVP going, maybe or not going."""
    return jsonify(events.rsvp(_db(), viewer(), event_id, read_json(p.RsvpInput).status))


# --- stories ------------------------------------------------------------------------------------


@hub_api.route("/stories", methods=["GET"])
@requires_auth
@pillar("stories")
def list_stories():
    """Published producer stories (and, for Hub admins and the featured business, drafts)."""
    return jsonify(stories.list_stories(_db(), viewer()))


@hub_api.route("/stories", methods=["POST"])
@requires_auth
@pillar("stories")
def create_story():
    """Write a producer story (Hub admins)."""
    data = read_json(p.StoryInput).model_dump()
    return jsonify(stories.create(_db(), viewer(), data)), 201


@hub_api.route("/stories/<story_id>", methods=["GET"])
@requires_auth
@pillar("stories")
def get_story(story_id):
    """One producer story."""
    return jsonify(stories.get(_db(), viewer(), story_id))


@hub_api.route("/stories/<story_id>", methods=["PATCH"])
@requires_auth
@pillar("stories")
def update_story(story_id):
    """Edit a story (Hub admins); a change after approval needs approval again."""
    data = read_json(p.StoryUpdateInput, validation_status=422).model_dump(exclude_unset=True)
    return jsonify(stories.update(_db(), viewer(), story_id, data))


@hub_api.route("/stories/<story_id>/request-approval", methods=["POST"])
@requires_auth
@pillar("stories")
def request_story_approval(story_id):
    """Send a draft to the featured business for approval (Hub admins)."""
    return jsonify(stories.request_approval(_db(), viewer(), story_id))


@hub_api.route("/stories/<story_id>/decision", methods=["POST"])
@requires_auth
@pillar("stories")
def decide_story(story_id):
    """Approve a story about your business, or ask for changes (needs hub.manage)."""
    data = read_json(p.StoryDecisionInput)
    return jsonify(stories.decide(_db(), viewer(), story_id, approve=data.approve, note=data.note))


@hub_api.route("/stories/<story_id>/withdraw", methods=["POST"])
@requires_auth
@pillar("stories")
def withdraw_story(story_id):
    """Withdraw consent for a story about your business (or a Hub admin withdraws it)."""
    return jsonify(stories.withdraw(_db(), viewer(), story_id, read_json(p.NoteInput).note))


@hub_api.route("/stories/<story_id>/reopen", methods=["POST"])
@requires_auth
@pillar("stories")
def reopen_story(story_id):
    """Reopen a withdrawn story as a draft (Hub admins)."""
    return jsonify(stories.reopen(_db(), viewer(), story_id))


@hub_api.route("/stories/<story_id>/publish", methods=["POST"])
@requires_auth
@pillar("stories")
def publish_story(story_id):
    """Publish an approved story (Hub admins)."""
    return jsonify(stories.publish(_db(), viewer(), story_id))


# --- safety -------------------------------------------------------------------------------------


@hub_api.route("/blocks", methods=["GET"])
@requires_auth
def list_blocks():
    """Members you've blocked."""
    return jsonify(moderation.list_blocks(_db(), viewer()))


@hub_api.route("/blocks/<member_id>", methods=["PUT"])
@requires_auth
def block_member(member_id):
    """Block a member: their content is hidden both ways and you can't message each other."""
    return jsonify(moderation.block(_db(), viewer(), member_id))


@hub_api.route("/blocks/anonymous", methods=["PUT"])
@requires_auth
@pillar("feed")
def block_anonymous_author():
    """Hide anonymous content from the author of this post or comment."""
    data = read_json(p.AnonymousBlockInput)
    return jsonify(moderation.block_anonymous(_db(), viewer(), data.target_type, data.target_id))


@hub_api.route("/blocks/<member_id>", methods=["DELETE"])
@requires_auth
def unblock_member(member_id):
    """Unblock a member."""
    return jsonify(moderation.unblock(_db(), viewer(), member_id))


@hub_api.route("/reports", methods=["POST"])
@requires_auth
@limiter.limit(LIMIT_REPORT, key_func=rate_key)
def create_report():
    """Report a post, comment, message, offer, event or member to the Hub admins."""
    data = read_json(p.ReportInput)
    _check_report_pillar(data.target_type)
    return jsonify(
        moderation.report(
            _db(),
            viewer(),
            target_type=data.target_type,
            target_id=data.target_id,
            reason=data.reason,
            details=data.details,
        )
    ), 201


def _check_report_pillar(target_type: str) -> None:
    needed = {"post": "feed", "comment": "feed", "message": "dms", "offer": "offers", "event": "events"}.get(
        target_type
    )
    if needed and not viewer().pillar(needed):
        from flask import abort

        abort(404)


@hub_api.route("/moderation/reports", methods=["GET"])
@requires_auth
def list_moderation_reports():
    """The moderation queue (Hub admins)."""
    status = _choice("status", ("open", "dismissed", "actioned"), "open")
    return jsonify(moderation.queue(_db(), viewer(), status=status))


@hub_api.route("/moderation/reports/<report_id>", methods=["POST"])
@requires_auth
def resolve_moderation_report(report_id):
    """Resolve a report: dismiss it, or action it (remove the content, suspend the member)."""
    data = read_json(p.ResolveReportInput)
    return jsonify(
        moderation.resolve(
            _db(),
            viewer(),
            report_id,
            outcome=data.outcome,
            remove_content=data.remove_content,
            suspend_member=data.suspend_member,
            note=data.note,
        )
    )


@hub_api.route("/moderation/members/<member_id>/suspension", methods=["PUT"])
@requires_auth
def set_platform_suspension(member_id):
    """Suspend or restore a member across Hub (Hub admins)."""
    data = read_json(p.SuspendInput)
    if data.suspended:
        return jsonify(moderation.suspend_platform(_db(), viewer(), member_id))
    return jsonify(moderation.restore_platform(_db(), viewer(), member_id))


@hub_api.route("/moderation/audit", methods=["GET"])
@requires_auth
def list_moderation_audit():
    """Recent Hub admin and moderation actions (Hub admins)."""
    return jsonify(moderation.audit_log(_db(), viewer()))
