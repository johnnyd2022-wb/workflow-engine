"""Whether an organisation's people may use Biz-E right now (SUSPENDED-ORG-LOCKOUT).

One gate, used by every way in that a person signs in or carries a session: password sign-in, the
2FA step after it, Google, passwordless passkeys, every signed-in request (``tenant_context``), and the
contract portal. The assistant's bearer tokens and Hub already refuse an organisation that is not
active, by reading the same status.

Only ``ACTIVE`` lets people in. Any other status is refused by default, so a status added later is
locked out until someone decides otherwise. ``CLOSING`` (ACCOUNT-CLOSE) is the one exception: until its
grace period ends an administrator may still sign in, to reopen the account or download records. The
closure feature decides who and what; the functions below hand over to it.
"""

from datetime import UTC, datetime

from flask import abort, jsonify, session
from sqlalchemy import update

from app.core.db.models.organisation import Organisation, OrganisationStatus
from app.core.db.models.user import User
from app.core.security.tenant_scope import unscoped
from app.observability import get_logger

LOGGER = get_logger(__name__)

SUSPENDED_MESSAGE = "This organisation's account is suspended. Contact Biz-E support."


def org_is_open(status) -> bool:
    return status == OrganisationStatus.ACTIVE


def org_status(db, org_id, *, hold=False):
    """``hold`` keeps the status from changing until the caller's transaction ends: for issuing a session."""
    query = db.query(Organisation.status).filter(Organisation.id == org_id)
    with unscoped():
        return (query.with_for_update(read=True) if hold else query).scalar()


def sign_in_refusal(db, user):
    """The answer to a correct password for someone whose organisation is not open, else None.

    Only reached after the password matched, so saying why gives nothing away to a guesser."""
    status = org_status(db, user.org_id)
    if org_is_open(status):
        return None
    if status == OrganisationStatus.CLOSING:
        from app.features.account_closure import routes as closure

        return closure.sign_in_refusal(db, user)
    return jsonify({"error": SUSPENDED_MESSAGE, "code": "org_suspended"}), 403


def may_sign_in(db, user) -> bool:
    """The same rule as ``sign_in_refusal``, for the ways in that refuse without saying why (Google, a passkey
    on its own): an open organisation, or a closing one its administrator can still reopen."""
    status = org_status(db, user.org_id)
    if status == OrganisationStatus.CLOSING:
        from app.features.account_closure import service as closure

        return closure.may_reopen(db, user)
    return org_is_open(status)


def end_session_unless_open(user, org) -> None:
    """Called by ``tenant_context`` on every signed-in request: a closed door ends the session.

    A closing organisation is left to ``closing_gate``, which ``tenant_context`` runs next."""
    if org_is_open(org.status) or org.status == OrganisationStatus.CLOSING:
        return
    LOGGER.info("session_ended_org_not_active", user_id=str(user.id), org_status=getattr(org.status, "value", None))
    session.clear()  # nosemgrep: bize-session-clear-without-rotate
    session.modified = True
    abort(401, "Session expired or account is unavailable")


def end_org_sessions(db, org_id) -> int:
    """End every session the organisation's people and its portal customers hold, so reopening the door
    later doesn't bring back a session from before. Staff: bumps ``users.session_generation`` (see
    ``session_stamp``). Portal: revokes the live sessions. Returns how many staff accounts it covered."""
    from app.features.contract_manufacturing.models.portal import PortalSession

    with unscoped():
        # Held first: a portal sign-in under way (``org_status(hold=True)``) commits before we revoke.
        db.query(Organisation.id).filter(Organisation.id == org_id).with_for_update().scalar()
        result = db.execute(
            update(User)
            .where(User.org_id == org_id)
            .values(session_generation=User.session_generation + 1)
            .execution_options(synchronize_session="fetch")
        )
        db.query(PortalSession).filter(PortalSession.org_id == org_id, PortalSession.revoked_at.is_(None)).update(
            {"revoked_at": datetime.now(UTC)}, synchronize_session=False
        )
    return result.rowcount or 0
