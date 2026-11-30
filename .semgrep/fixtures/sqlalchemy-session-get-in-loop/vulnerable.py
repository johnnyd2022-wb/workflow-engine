# Fixture: the code the rule sqlalchemy-session-get-in-loop must FIRE on.
#
# The shape of app/features/hub/services/events.py's cancel(): one primary-key SELECT per
# RSVP. session.get() skips the query only when the row is already in the identity map.

from app.features.hub.models import HubMember


def notify_going(db, member_ids, notify):
    for member_id in member_ids:
        notify(db.get(HubMember, member_id))


def members(session, member_ids):
    return [session.get(HubMember, member_id) for member_id in member_ids]
