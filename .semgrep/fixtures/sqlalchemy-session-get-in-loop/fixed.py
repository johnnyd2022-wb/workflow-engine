# Fixture: the code the rule sqlalchemy-session-get-in-loop must stay SILENT on.
#
# One batched query before the loop. A dict's .get() in a loop is not a database call, and
# neither is a single session.get() outside one.

from app.features.hub.models import HubMember


def notify_going(db, member_ids, notify):
    members = {m.id: m for m in db.query(HubMember).filter(HubMember.id.in_(member_ids)).all()}
    for member_id in member_ids:
        notify(members.get(member_id))


def one_member(session, member_id, overrides):
    member = session.get(HubMember, member_id)
    for key in overrides:
        overrides.get(key)
    return member
