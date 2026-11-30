"""Producer Hub tables. Imported for side effects by ``app.core.db.models`` and Alembic's env."""

from app.features.hub.models.events import HubEvent, HubEventRsvp
from app.features.hub.models.feed import HubComment, HubPost, HubReaction
from app.features.hub.models.groups import HubGroup, HubGroupMember
from app.features.hub.models.members import HubBusinessProfile, HubMember, HubOrgSettings, HubPlatformAdmin
from app.features.hub.models.messages import HubConversation, HubMessage
from app.features.hub.models.offers import HubOffer, HubOrderRequest
from app.features.hub.models.safety import HubAnonymousBlock, HubAuditEvent, HubBlock, HubNotification, HubReport
from app.features.hub.models.stories import HubStory

__all__ = [
    "HubAuditEvent",
    "HubAnonymousBlock",
    "HubBlock",
    "HubBusinessProfile",
    "HubComment",
    "HubConversation",
    "HubEvent",
    "HubEventRsvp",
    "HubGroup",
    "HubGroupMember",
    "HubMember",
    "HubMessage",
    "HubNotification",
    "HubOffer",
    "HubOrderRequest",
    "HubOrgSettings",
    "HubPlatformAdmin",
    "HubPost",
    "HubReaction",
    "HubReport",
    "HubStory",
]

# Registered with the models so every writer of users, roles and entitlements is covered: the
# app, the admin site and the CLI all import the models.
from app.features.hub.services.membership_hook import register_membership_hook  # noqa: E402

register_membership_hook()
